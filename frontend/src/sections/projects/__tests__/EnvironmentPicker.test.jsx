/* eslint-disable react/prop-types */
import React from "react";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { describe, expect, it, vi } from "vitest";
import { palette } from "src/theme/palette";

const filterValues = vi.hoisted(() => ({ calls: [], values: null }));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardFilterValues: (args) => {
    filterValues.calls.push(args);
    return {
      data: {
        pages: [
          {
            values: filterValues.values || [{ value: "production" }, "staging"],
          },
        ],
      },
      isLoading: false,
    };
  },
}));

import EnvironmentPicker from "../EnvironmentPicker";
import {
  ENVIRONMENT_COLUMN_ID,
  environmentFilter,
  useEnvironmentScopedFilters,
  withEnvironmentFilter,
} from "../observeEnvironment";
import { toBackendFilters } from "../LLMTracing/common";

const theme = createTheme({ palette: palette("light") });

const MODEL_FILTER = {
  column_id: "model",
  filter_config: {
    col_type: "SYSTEM_METRIC",
    filter_type: "text",
    filter_op: "equals",
    filter_value: "gpt-4o",
  },
};

// Stands in for an Observe view: it narrows its request filters the way the
// views (LLMTracingView, Sessions-view, UsersView) do and prints them.
function TraceListProbe({ filters }) {
  const scoped = useEnvironmentScopedFilters(filters);
  return (
    <pre data-testid="trace-list-filters">
      {JSON.stringify(toBackendFilters(scoped))}
    </pre>
  );
}

const renderPage = (initialEntry = "/projects/p1/observe") =>
  render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <ThemeProvider theme={theme}>
        <EnvironmentPicker projectId="p1" />
        <TraceListProbe filters={[MODEL_FILTER]} />
      </ThemeProvider>
    </MemoryRouter>,
  );

const requestFilters = () =>
  JSON.parse(screen.getByTestId("trace-list-filters").textContent);

describe("environment filter helpers", () => {
  it("builds an exact system-column filter on the hot environment column", () => {
    expect(environmentFilter("production")).toEqual({
      column_id: ENVIRONMENT_COLUMN_ID,
      filter_config: {
        col_type: "SYSTEM_METRIC",
        filter_type: "text",
        filter_op: "equals",
        filter_value: "production",
      },
    });
    expect(ENVIRONMENT_COLUMN_ID).toBe("environment");
  });

  it("leaves filters untouched for all environments", () => {
    const filters = [MODEL_FILTER];
    expect(withEnvironmentFilter(filters, "")).toBe(filters);
    expect(withEnvironmentFilter(filters, null)).toBe(filters);
  });

  it("replaces an existing environment filter instead of stacking", () => {
    const next = withEnvironmentFilter(
      [MODEL_FILTER, environmentFilter("staging")],
      "production",
    );
    expect(next).toEqual([MODEL_FILTER, environmentFilter("production")]);
  });
});

describe("EnvironmentPicker", () => {
  it("lists the project's environments from the filter-values read", () => {
    filterValues.calls.length = 0;
    renderPage();
    expect(filterValues.calls.at(-1)).toMatchObject({
      metricName: "environment",
      metricType: "system_metric",
      projectIds: ["p1"],
    });
    fireEvent.mouseDown(screen.getByRole("combobox", { name: /environment/i }));
    const list = within(screen.getByRole("listbox"));
    expect(list.getByText("All environments")).toBeTruthy();
    expect(list.getByText("production")).toBeTruthy();
    expect(list.getByText("staging")).toBeTruthy();
  });

  it("narrows the trace list query to the picked environment", () => {
    renderPage();
    expect(requestFilters()).toEqual([MODEL_FILTER]);

    fireEvent.mouseDown(screen.getByRole("combobox", { name: /environment/i }));
    fireEvent.click(within(screen.getByRole("listbox")).getByText("staging"));

    expect(requestFilters()).toEqual([
      MODEL_FILTER,
      environmentFilter("staging"),
    ]);

    fireEvent.mouseDown(screen.getByRole("combobox", { name: /environment/i }));
    fireEvent.click(
      within(screen.getByRole("listbox")).getByText("All environments"),
    );
    expect(requestFilters()).toEqual([MODEL_FILTER]);
  });

  it("reads the environment from the URL so every Observe tab shares it", () => {
    renderPage("/projects/p1/observe?environment=production");
    expect(requestFilters()).toEqual([
      MODEL_FILTER,
      environmentFilter("production"),
    ]);
  });
});

describe("environment pick lifetime", () => {
  it("stops narrowing lists once the picker unmounts", () => {
    const view = render(
      <MemoryRouter initialEntries={["/projects/p1/observe?environment=prod"]}>
        <ThemeProvider theme={theme}>
          <EnvironmentPicker projectId="p1" />
        </ThemeProvider>
      </MemoryRouter>,
    );
    view.unmount();
    render(<TraceListProbe filters={[MODEL_FILTER]} />);
    expect(requestFilters()).toEqual([MODEL_FILTER]);
  });
});

// The URL value is read and written as the raw string: a JSON parse would
// turn "1.0" into 1 and "null" into "all environments".
function LocationProbe() {
  const { search } = useLocation();
  return <output data-testid="location-search">{search}</output>;
}

const renderPageWithLocation = (initialEntry) =>
  render(
    <MemoryRouter initialEntries={[initialEntry]}>
      <ThemeProvider theme={theme}>
        <EnvironmentPicker projectId="p1" />
        <TraceListProbe filters={[MODEL_FILTER]} />
        <LocationProbe />
      </ThemeProvider>
    </MemoryRouter>,
  );

const urlEnvironment = () =>
  new URLSearchParams(screen.getByTestId("location-search").textContent).get(
    "environment",
  );

describe("environment URL value", () => {
  it.each(["1.0", "null", "true", "007"])(
    "reads %s from the URL as that exact environment name",
    (name) => {
      filterValues.values = null;
      renderPage(
        `/projects/p1/observe?environment=${encodeURIComponent(name)}`,
      );
      expect(requestFilters()).toEqual([MODEL_FILTER, environmentFilter(name)]);
      expect(
        screen.getByRole("combobox", { name: /environment/i }),
      ).toHaveTextContent(name);
    },
  );

  it("writes the picked environment to the URL as the raw string", () => {
    filterValues.values = ["1.0", "null"];
    try {
      renderPageWithLocation("/projects/p1/observe?tab=traces");

      fireEvent.mouseDown(
        screen.getByRole("combobox", { name: /environment/i }),
      );
      fireEvent.click(within(screen.getByRole("listbox")).getByText("1.0"));
      expect(urlEnvironment()).toBe("1.0");
      expect(requestFilters()).toEqual([
        MODEL_FILTER,
        environmentFilter("1.0"),
      ]);

      fireEvent.mouseDown(
        screen.getByRole("combobox", { name: /environment/i }),
      );
      fireEvent.click(within(screen.getByRole("listbox")).getByText("null"));
      expect(urlEnvironment()).toBe("null");
      expect(requestFilters()).toEqual([
        MODEL_FILTER,
        environmentFilter("null"),
      ]);
      // Other URL state is kept.
      expect(
        new URLSearchParams(
          screen.getByTestId("location-search").textContent,
        ).get("tab"),
      ).toBe("traces");
    } finally {
      filterValues.values = null;
    }
  });
});
