import React from "react";
import { fireEvent, screen, waitFor } from "@testing-library/react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { render } from "src/utils/test-utils";
import {
  apiFiltersToPanelRows,
  panelRowsToApiFilters,
} from "src/sections/projects/observeFilterConfig";

const filterValueCalls = vi.hoisted(() => []);

vi.mock("src/hooks/useDashboards", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    useDashboardMetrics: () => ({
      data: [
        {
          name: "environment",
          display_name: "Environment",
          category: "system_metric",
          source: "traces",
          type: "string",
          property_id: "system_attribute:traces:environment",
        },
        {
          name: "release",
          display_name: "Release",
          category: "system_metric",
          source: "traces",
          type: "string",
          property_id: "system_attribute:traces:release",
        },
      ],
      isLoading: false,
    }),
    usePropertyCatalog: () => ({
      data: [],
      metrics: [],
      isLoading: false,
      isError: false,
      error: null,
      hasNextPage: false,
      isFetchingNextPage: false,
      fetchNextPage: vi.fn(),
    }),
    useDashboardFilterValues: (args) => {
      filterValueCalls.push(args);
      const byMetric = {
        environment: ["prod", "staging"],
        release: ["v2.1.0", "v2.2.0"],
      };
      return {
        data: byMetric[args?.metricName] || [],
        isLoading: false,
        isError: false,
        queryReadState: { queryComplete: true, queryStatus: "complete" },
        browseStatus: "exhausted",
        browseLimitReached: false,
        fetchNextPage: vi.fn(),
        hasNextPage: false,
        isFetchingNextPage: false,
        isFetchNextPageError: false,
        continuationKey: "",
        retryFreshPage: vi.fn(),
        isRetryingFreshPage: false,
        refetch: vi.fn(),
      };
    },
  };
});

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: null }),
}));

import TraceFilterPanel, {
  getTraceFilterFields,
  mergeTraceFilterProperties,
} from "../TraceFilterPanel";

describe("Environment and Release filters in TraceFilterPanel", () => {
  beforeEach(() => {
    filterValueCalls.length = 0;
  });

  it("exposes environment and release in trace, span, and default filter fields", () => {
    for (const tab of ["trace", "spans", undefined]) {
      const fields = getTraceFilterFields(tab);
      expect(fields).toEqual(
        expect.arrayContaining([
          expect.objectContaining({
            value: "environment",
            label: "Environment",
            type: "string",
          }),
          expect.objectContaining({
            value: "release",
            label: "Release",
            type: "string",
          }),
        ]),
      );
    }
  });

  it("deduplicates catalog entries and pins canonical SYSTEM_METRIC identities", () => {
    const merged = mergeTraceFilterProperties({
      tab: "trace",
      source: "traces",
      dynamicProperties: [
        {
          id: "environment",
          name: "Environment",
          category: "system",
          apiColType: "SYSTEM_METRIC",
          type: "string",
          registryId: "system_attribute:traces:environment",
        },
        {
          id: "release",
          name: "Release",
          category: "system",
          apiColType: "SYSTEM_METRIC",
          type: "string",
          registryId: "system_attribute:traces:release",
        },
      ],
    });
    const envMatches = merged.filter((prop) => prop.id === "environment");
    const relMatches = merged.filter((prop) => prop.id === "release");
    expect(envMatches).toHaveLength(1);
    expect(relMatches).toHaveLength(1);
    expect(envMatches[0]).toMatchObject({
      id: "environment",
      name: "Environment",
      category: "system",
      apiColType: "SYSTEM_METRIC",
      registryId: "system_attribute:traces:environment",
    });
    expect(relMatches[0]).toMatchObject({
      id: "release",
      name: "Release",
      category: "system",
      apiColType: "SYSTEM_METRIC",
      registryId: "system_attribute:traces:release",
    });
  });

  it("round-trips environment and release panel rows cleanly through the wire filter format", () => {
    const rows = [
      {
        field: "environment",
        registryId: "system_attribute:traces:environment",
        fieldName: "Environment",
        fieldCategory: "system",
        fieldType: "string",
        apiColType: "SYSTEM_METRIC",
        operator: "equals",
        value: "prod",
      },
      {
        field: "release",
        registryId: "system_attribute:traces:release",
        fieldName: "Release",
        fieldCategory: "system",
        fieldType: "string",
        apiColType: "SYSTEM_METRIC",
        operator: "in",
        value: ["v2.1.0", "v2.2.0"],
      },
    ];
    const apiFilters = panelRowsToApiFilters(rows);
    expect(apiFilters).toEqual([
      expect.objectContaining({
        column_id: "environment",
        property_id: "system_attribute:traces:environment",
        filter_config: expect.objectContaining({
          col_type: "SYSTEM_METRIC",
          filter_type: "text",
          filter_op: "equals",
          filter_value: "prod",
        }),
      }),
      expect.objectContaining({
        column_id: "release",
        property_id: "system_attribute:traces:release",
        filter_config: expect.objectContaining({
          col_type: "SYSTEM_METRIC",
          filter_type: "text",
          filter_op: "in",
          filter_value: ["v2.1.0", "v2.2.0"],
        }),
      }),
    ]);

    const restored = apiFiltersToPanelRows(apiFilters);
    expect(restored).toHaveLength(2);
    expect(restored[0]).toMatchObject({
      field: "environment",
      apiColType: "SYSTEM_METRIC",
      operator: "equals",
      value: ["prod"],
    });
    expect(restored[1]).toMatchObject({
      field: "release",
      apiColType: "SYSTEM_METRIC",
      operator: "in",
      value: ["v2.1.0", "v2.2.0"],
    });
    expect(panelRowsToApiFilters(restored)).toEqual(apiFilters);
    expect(apiFiltersToPanelRows([])).toBeNull();
  });

  it("renders Environment and Release pickers, fetches values, selects, and clears cleanly", async () => {
    const anchor = document.createElement("button");
    document.body.appendChild(anchor);
    const onApply = vi.fn();
    const onClear = vi.fn();
    const onClose = vi.fn();

    render(
      <TraceFilterPanel
        anchorEl={anchor}
        open
        onClose={onClose}
        onApply={onApply}
        onClear={onClear}
        currentFilters={[]}
        tab="trace"
        source="traces"
        projectId="p1"
      />,
    );

    fireEvent.click(screen.getByRole("button", { name: "Property" }));
    const envOption = document.querySelector(
      '[data-filter-property-option="environment"]',
    );
    const relOption = document.querySelector(
      '[data-filter-property-option="release"]',
    );
    expect(envOption).toBeInTheDocument();
    expect(relOption).toBeInTheDocument();

    fireEvent.click(envOption);
    const envValueTrigger = await screen.findByText("Select values...");
    fireEvent.click(envValueTrigger);
    await waitFor(() => {
      expect(
        filterValueCalls.some(
          (call) =>
            call?.metricName === "environment" &&
            call?.metricType === "system_metric" &&
            call?.projectIds?.[0] === "p1",
        ),
      ).toBe(true);
    });

    const prodOption = await screen.findByText("prod");
    fireEvent.click(prodOption);

    await waitFor(() => {
      expect(onApply).toHaveBeenCalled();
    });
    const lastApplied = onApply.mock.calls.at(-1)[0];
    expect(lastApplied).toEqual(
      expect.arrayContaining([
        expect.objectContaining({
          field: "environment",
          apiColType: "SYSTEM_METRIC",
          value: ["prod"],
        }),
      ]),
    );
    const wire = panelRowsToApiFilters(lastApplied);
    expect(wire[0].column_id).toBe("environment");
    expect(wire[0].filter_config.col_type).toBe("SYSTEM_METRIC");

    // Add a second row and verify Release option queries filter values & applies.
    const addFilterBtn = screen.getByRole("button", { name: /add filter/i });
    fireEvent.click(addFilterBtn);
    const propertyButtons = screen.getAllByRole("button", { name: "Property" });
    fireEvent.click(propertyButtons[propertyButtons.length - 1]);
    const relOption2 = document.querySelector(
      '[data-filter-property-option="release"]',
    );
    expect(relOption2).toBeInTheDocument();
    fireEvent.click(relOption2);
    const relValueTrigger = await screen.findByText("Select values...");
    fireEvent.click(relValueTrigger);
    await waitFor(() => {
      expect(
        filterValueCalls.some(
          (call) =>
            call?.metricName === "release" &&
            call?.metricType === "system_metric" &&
            call?.projectIds?.[0] === "p1",
        ),
      ).toBe(true);
    });
    const relValue = await screen.findByText("v2.1.0");
    fireEvent.click(relValue);

    await waitFor(() => {
      const latest = onApply.mock.calls.at(-1)[0];
      expect(
        latest.some(
          (row) =>
            row.field === "release" &&
            row.apiColType === "SYSTEM_METRIC" &&
            Array.isArray(row.value) &&
            row.value.includes("v2.1.0"),
        ),
      ).toBe(true);
    });

    const clearButton = document.querySelector(
      '[data-filter-panel-action="clear"]',
    );
    expect(clearButton).toBeInTheDocument();
    fireEvent.click(clearButton);
    await waitFor(() => {
      expect(onApply).toHaveBeenLastCalledWith(null);
      expect(onClose).toHaveBeenCalledTimes(1);
    });

    document.body.removeChild(anchor);
  });
});
