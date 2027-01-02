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
import { combineGraphFilters, isCreatedAtFilter } from "../graphFilterUtils";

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

  it("gives both graphs the topic the list is narrowed to", () => {
    render(
      <ThemeProvider theme={createTheme()}>
        <CompareGraphPair {...baseProps} showCompare topic="want:t1" />
      </ThemeProvider>,
    );
    expect(renderedGraphs.map((graph) => graph.topic)).toEqual([
      "want:t1",
      "want:t1",
    ]);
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
      dateFilter: baseProps.compareDateFilter,
      graphEndpoint: baseProps.graphEndpoint,
      trafficLabel: "sessions",
      hasActiveFilter: true,
    });
    expect(compareProps.lineColorOverride).toBeTruthy();
    expect(compareProps.barColorOverride).toBeTruthy();
  });

  it("sends each panel filter once, so 16 of them stay within the server's limit of 32", () => {
    const panelFilters = Array.from({ length: 16 }, (_, index) => ({
      column_id: `attribute_${index}`,
      filter_config: {
        filter_type: "text",
        filter_op: "equals",
        filter_value: `value-${index}`,
      },
    }));
    const pageFilter = { column_id: "status", filter_config: {} };

    render(
      <ThemeProvider theme={createTheme()}>
        <CompareGraphPair
          {...baseProps}
          showCompare
          // The pages pass their whole list and the panel's part of it.
          primaryFilters={[pageFilter, ...panelFilters]}
          primaryExtraFilters={panelFilters}
          compareFilters={[pageFilter, ...panelFilters]}
          compareExtraFilters={panelFilters}
        />
      </ThemeProvider>,
    );

    expect(renderedGraphs).toHaveLength(2);
    renderedGraphs.forEach((graph) => {
      const sent = combineGraphFilters({
        filters: graph.filters,
        extraFilters: graph.extraFilters,
        metricFilters: [],
        dateFilter: {
          dateFilter: ["2026-12-14T00:00:00Z", "2026-12-21T00:00:00Z"],
        },
        hasEvalFilter: false,
      });
      const names = sent.map((filter) => filter.column_id);
      expect(new Set(names).size).toBe(names.length);
      expect(sent.length).toBeLessThanOrEqual(32);
      expect(graph.hasActiveFilter).toBe(true);
    });
  });

  it("uses compareDateFilter instead of primary created_at when primary created_at is stripped for compareFilters", () => {
    const primaryStart = "2026-12-14T00:00:00.000Z";
    const primaryEnd = "2026-12-21T00:00:00.000Z";
    const compareStart = "2026-11-21T00:00:00.000Z";
    const compareEnd = "2026-12-21T00:00:00.000Z";

    const validatedFilters = [
      {
        column_id: "status",
        filter_config: { filter_type: "text", filter_op: "equals", filter_value: "ok" },
      },
      {
        column_id: "created_at",
        filter_config: {
          filter_type: "datetime",
          filter_op: "between",
          filter_value: [primaryStart, primaryEnd],
        },
      },
    ];
    const compareBaseFilters = validatedFilters.filter(
      (f) => !isCreatedAtFilter(f),
    );
    const compareDateFilter = {
      dateOption: "30D",
      dateFilter: [new Date(compareStart), new Date(compareEnd)],
    };

    render(
      <ThemeProvider theme={createTheme()}>
        <CompareGraphPair
          {...baseProps}
          showCompare
          primaryFilters={validatedFilters}
          primaryExtraFilters={[]}
          primaryDateFilter={{
            dateOption: "7D",
            dateFilter: [new Date(primaryStart), new Date(primaryEnd)],
          }}
          compareFilters={compareBaseFilters}
          compareExtraFilters={[]}
          compareDateFilter={compareDateFilter}
        />
      </ThemeProvider>,
    );

    const compareProps = renderedGraphs.find(
      (g) => g.graphLabel === "Compare Graph",
    );
    const combinedCompare = combineGraphFilters({
      filters: compareProps.filters,
      extraFilters: compareProps.extraFilters,
      metricFilters: [],
      dateFilter: compareProps.dateFilter,
      hasEvalFilter: false,
    });
    const createdAtFilters = combinedCompare.filter(isCreatedAtFilter);
    expect(createdAtFilters).toHaveLength(1);
    expect(createdAtFilters[0].filter_config.filter_value).toEqual([
      compareStart,
      compareEnd,
    ]);
  });
});
