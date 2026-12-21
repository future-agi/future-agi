import React from "react";
import { cleanup, fireEvent, render, screen } from "@testing-library/react";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { afterEach, describe, expect, it, vi } from "vitest";

const { renderedGraphs } = vi.hoisted(() => ({
  renderedGraphs: [],
}));

vi.mock("../PrimaryGraph", () => ({
  default: (props) => {
    renderedGraphs.push(props);
    return (
      <div data-testid={`graph-${props.graphLabel}`}>
        <span>{props.graphLabel}</span>
        <span>{props.showDateFilter ? "date-on" : "date-off"}</span>
        {props.onFilterToggle && (
          <button
            type="button"
            data-testid={`filter-${props.graphLabel}`}
            onClick={props.onFilterToggle}
          >
            Filter
          </button>
        )}
      </div>
    );
  },
}));

import CompareGraphPair from "../CompareGraphPair";

afterEach(() => {
  cleanup();
  renderedGraphs.length = 0;
});

const baseProps = {
  observeId: "proj-1",
  graphEndpoint: "/tracer/sessions/graph/",
  defaultMetric: "latency",
  primaryGraphLabel: "Session Metrics",
  trafficLabel: "sessions",
  primaryFilters: [{ column_id: "status", filter_config: {} }],
  primaryExtraFilters: [{ column_id: "status", filter_config: {} }],
  primaryDateFilter: { dateOption: "7D" },
  onPrimaryDateFilterChange: vi.fn(),
  compareFilters: [{ column_id: "env", filter_config: {} }],
  compareExtraFilters: [{ column_id: "env", filter_config: {} }],
  compareDateFilter: { dateOption: "30D" },
  onCompareDateFilterChange: vi.fn(),
  onCompareFilterToggle: vi.fn(),
};

describe("CompareGraphPair", () => {
  it("renders only the primary graph without per-graph date/filter controls when compare is off", () => {
    render(
      <ThemeProvider theme={createTheme()}>
        <CompareGraphPair {...baseProps} showCompare={false} />
      </ThemeProvider>,
    );

    expect(screen.getByTestId("graph-Session Metrics")).toBeTruthy();
    expect(screen.queryByTestId("graph-Compare Graph")).toBeNull();
    expect(screen.getByTestId("graph-Session Metrics").textContent).toContain(
      "date-off",
    );
    expect(screen.queryByTestId("filter-Session Metrics")).toBeNull();
  });

  it("renders both primary and compare graphs with independent date/filter wiring when compare is on", () => {
    const onCompareFilterToggle = vi.fn();
    render(
      <ThemeProvider theme={createTheme({ palette: { mode: "dark" } })}>
        <CompareGraphPair
          {...baseProps}
          showCompare
          onCompareFilterToggle={onCompareFilterToggle}
        />
      </ThemeProvider>,
    );

    expect(screen.getByTestId("graph-Session Metrics")).toBeTruthy();
    expect(screen.getByTestId("graph-Compare Graph")).toBeTruthy();
    expect(screen.getByTestId("graph-Session Metrics").textContent).toContain(
      "date-on",
    );
    expect(screen.getByTestId("graph-Compare Graph").textContent).toContain(
      "date-on",
    );

    fireEvent.click(screen.getByTestId("filter-Session Metrics"));
    fireEvent.click(screen.getByTestId("filter-Compare Graph"));

    expect(onCompareFilterToggle).toHaveBeenNthCalledWith(
      1,
      expect.any(Object),
      "primary",
    );
    expect(onCompareFilterToggle).toHaveBeenNthCalledWith(
      2,
      expect.any(Object),
      "compare",
    );

    const compareProps = renderedGraphs.find(
      (g) => g.graphLabel === "Compare Graph",
    );
    expect(compareProps).toMatchObject({
      filters: baseProps.compareFilters,
      extraFilters: baseProps.compareExtraFilters,
      dateFilter: baseProps.compareDateFilter,
      graphEndpoint: baseProps.graphEndpoint,
      trafficLabel: "sessions",
      hasActiveFilter: true,
    });
    expect(compareProps.lineColorOverride).toBeTruthy();
    expect(compareProps.barColorOverride).toBeTruthy();
  });
});
