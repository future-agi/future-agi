import React from "react";
import { render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";

import { palette } from "src/theme/palette";
import { typography } from "src/theme/typography";

import ErrorAnalytics from "../ErrorAnalytics";

// The budget category's full name, "Budget limit", is never cut to
// "Blocked by your bud…" in the Errors by group chart or the Top errors
// table or cards, at a phone, tablet or desktop width.

const FULL = "Budget limit";
const charts = vi.hoisted(() => ({ props: [] }));
vi.mock("react-apexcharts", () => ({
  default: (props) => {
    charts.props.push(props);
    return <div data-testid={`chart-${props.type}`} />;
  },
}));
vi.mock("ag-grid-react", () => import("../../logs/__tests__/fakeAgGrid"));
vi.mock("../hooks/useAnalyticsErrors", () => ({
  useAnalyticsErrors: () => ({
    isLoading: false,
    data: {
      breakdown: [
        { name: "budget", error_count: 9 },
        { name: "rate_limit", error_count: 7 },
      ],
      error_timeseries: [],
      top_errors: [],
    },
  }),
}));

const original = window.matchMedia;
function setWidth(width) {
  window.matchMedia = vi.fn((query) => {
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    return {
      matches: Boolean(max) && width <= Number(max[1]),
      media: query,
      onchange: null,
      addListener: () => {},
      removeListener: () => {},
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => false,
    };
  });
}
afterEach(() => {
  window.matchMedia = original;
  charts.props = [];
});

const view = () =>
  render(
    <ThemeProvider
      theme={createTheme({ palette: palette("light"), typography })}
    >
      <ErrorAnalytics
        start="2026-11-20T00:00:00Z"
        end="2026-11-21T00:00:00Z"
        granularity="hour"
        groupBy="error_category"
        onGroupByChange={() => {}}
      />
    </ThemeProvider>,
  );

const clipped = (el) => {
  for (let n = el; n && n !== document.body; n = n.parentElement) {
    const style = getComputedStyle(n);
    if (style.textOverflow === "ellipsis" || style.whiteSpace === "nowrap")
      return true;
    if (/noWrap/.test(n.className || "")) return true;
  }
  return false;
};

describe.each([390, 768, 1440])("Errors by Category at %i px", (width) => {
  it("shows the whole budget label, wrapping rather than clipping", () => {
    setWidth(width);
    view();
    const label = screen
      .getAllByText(FULL)
      .find((el) => !el.closest('[data-testid^="chart-"]'));
    expect(label).toBeTruthy();
    expect(label.textContent).toBe(FULL);
    expect(clipped(label)).toBe(false);
  });

  it("keeps the whole label available to assistive tech", () => {
    setWidth(width);
    view();
    const named = screen.getAllByLabelText(new RegExp(FULL));
    expect(named.length).toBeGreaterThan(0);
  });

  it("lets the chart axis hold the whole label", () => {
    setWidth(width);
    view();
    const bar = charts.props.filter((p) => p.type === "bar").at(-1);
    expect(bar.options.xaxis.categories).toContain(FULL);
    const max = bar.options.yaxis.labels.maxWidth;
    // 12px Inter: the longest category name needs about 180 px.
    expect(max).toBeGreaterThanOrEqual(200);
  });
});
