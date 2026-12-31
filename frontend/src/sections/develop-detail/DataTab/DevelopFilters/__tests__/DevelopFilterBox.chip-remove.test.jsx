import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, render, waitFor } from "src/utils/test-utils";
import {
  useDevelopFilterStore,
  useDevelopSelectedRowsStore,
} from "../../../states";

const harness = vi.hoisted(() => ({
  filterChipsProps: null,
  filterPanelProps: null,
  onFilterChanged: vi.fn(),
  setServerSideSelectionState: vi.fn(),
  deselectAll: vi.fn(),
  columns: [
    {
      field: "gui_step_count",
      headerName: "gui_step_count",
      col: { id: "gui_step_count", name: "gui_step_count", data_type: "text" },
    },
  ],
}));

vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDatasetColumnConfig: () => harness.columns,
  useGetJsonColumnSchema: () => ({ data: undefined }),
}));
vi.mock("src/routes/hooks", () => ({
  useParams: () => ({ dataset: "dataset-chip-remove" }),
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    gridApi: {
      current: {
        onFilterChanged: harness.onFilterChanged,
        setServerSideSelectionState: harness.setServerSideSelectionState,
        deselectAll: harness.deselectAll,
      },
    },
  }),
}));
vi.mock("src/api/develop/row-collab", () => ({
  useAssignments: () => ({ data: undefined }),
  useTranslateInfo: () => ({ data: undefined }),
}));
vi.mock("src/hooks/use-ai-filter", () => ({
  useAIFilter: () => ({ parseQuery: vi.fn(), loading: false, error: null }),
}));
vi.mock("src/sections/projects/LLMTracing/FilterChips", () => ({
  default: (props) => {
    harness.filterChipsProps = props;
    return null;
  },
}));
vi.mock("src/sections/projects/LLMTracing/TraceFilterPanel", () => ({
  default: (props) => {
    harness.filterPanelProps = props;
    return null;
  },
}));

import DevelopFilterBox from "../DevelopFilterBox";
import { addColumnFilter } from "../../DataGrid/gridFilterActions";

afterEach(() => {
  cleanup();
  useDevelopFilterStore.getState().resetFilters();
  useDevelopSelectedRowsStore.setState({ selectAll: false, toggledNodes: [] });
  harness.filterChipsProps = null;
  harness.filterPanelProps = null;
  harness.onFilterChanged.mockReset();
  harness.setServerSideSelectionState.mockReset();
  harness.deselectAll.mockReset();
});

describe("DevelopFilterBox chip removal", () => {
  it("resets useDevelopFilterStore to one empty default row when removing the last active chip", async () => {
    useDevelopFilterStore.getState().setFilters(() => [
      {
        id: "f-1",
        columnId: "gui_step_count",
        filterConfig: {
          filterType: "text",
          filterOp: "equals",
          filterValue: "Passed",
        },
        _meta: { parentProperty: "" },
      },
    ]);

    render(
      <QueryClientProvider client={new QueryClient()}>
        <DevelopFilterBox />
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(harness.filterChipsProps?.extraFilters).toHaveLength(1),
    );

    await act(async () => harness.filterChipsProps.onRemoveFilter(0));

    expect(useDevelopFilterStore.getState().filters).toEqual([
      {
        id: expect.any(String),
        columnId: "",
        filterConfig: {
          filterType: "text",
          filterOp: "equals",
          filterValue: "",
        },
        _meta: { parentProperty: "" },
      },
    ]);
    expect(harness.onFilterChanged).toHaveBeenCalledTimes(1);
  });

  it("clears Select-All in both grid API and store when removing a filter chip", async () => {
    useDevelopFilterStore.getState().setFilters(() => [
      {
        id: "f-1",
        columnId: "gui_step_count",
        filterConfig: {
          filterType: "text",
          filterOp: "equals",
          filterValue: "Passed",
        },
        _meta: { parentProperty: "" },
      },
    ]);
    useDevelopSelectedRowsStore.setState({
      selectAll: true,
      toggledNodes: ["r2"],
    });

    render(
      <QueryClientProvider client={new QueryClient()}>
        <DevelopFilterBox />
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(harness.filterChipsProps?.extraFilters).toHaveLength(1),
    );

    await act(async () => harness.filterChipsProps.onRemoveFilter(0));

    expect(harness.setServerSideSelectionState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });
    expect(harness.deselectAll).toHaveBeenCalledTimes(1);
    expect(useDevelopSelectedRowsStore.getState()).toMatchObject({
      selectAll: false,
      toggledNodes: [],
    });
    expect(harness.onFilterChanged).toHaveBeenCalledTimes(1);
  });

  it("preserves explicit individual ticks across chip removal, clear-all, filter panel apply, and header filter", async () => {
    useDevelopFilterStore.getState().setFilters(() => [
      {
        id: "f-1",
        columnId: "gui_step_count",
        filterConfig: {
          filterType: "text",
          filterOp: "equals",
          filterValue: "Passed",
        },
        _meta: { parentProperty: "" },
      },
    ]);
    useDevelopSelectedRowsStore.setState({
      selectAll: false,
      toggledNodes: ["r1", "r3"],
    });

    render(
      <QueryClientProvider client={new QueryClient()}>
        <DevelopFilterBox />
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(harness.filterChipsProps?.extraFilters).toHaveLength(1),
    );

    // 1. Removing a filter chip keeps explicit individual ticks.
    await act(async () => harness.filterChipsProps.onRemoveFilter(0));
    expect(harness.setServerSideSelectionState).not.toHaveBeenCalled();
    expect(harness.deselectAll).not.toHaveBeenCalled();
    expect(useDevelopSelectedRowsStore.getState()).toMatchObject({
      selectAll: false,
      toggledNodes: ["r1", "r3"],
    });

    // 2. Applying a filter via the filter panel keeps explicit individual ticks.
    await act(async () =>
      harness.filterPanelProps.onApply([
        {
          field: "gui_step_count",
          fieldType: "string",
          operator: "equals",
          value: "Failed",
        },
      ]),
    );
    expect(harness.setServerSideSelectionState).not.toHaveBeenCalled();
    expect(harness.deselectAll).not.toHaveBeenCalled();
    expect(useDevelopSelectedRowsStore.getState()).toMatchObject({
      selectAll: false,
      toggledNodes: ["r1", "r3"],
    });

    // 3. Clearing all chips keeps explicit individual ticks.
    await waitFor(() =>
      expect(harness.filterChipsProps?.extraFilters).toHaveLength(1),
    );
    await act(async () => harness.filterChipsProps.onClearAll());
    expect(harness.setServerSideSelectionState).not.toHaveBeenCalled();
    expect(harness.deselectAll).not.toHaveBeenCalled();
    expect(useDevelopSelectedRowsStore.getState()).toMatchObject({
      selectAll: false,
      toggledNodes: ["r1", "r3"],
    });

    // 4. Adding a one-click header filter keeps explicit individual ticks,
    //    while Select-All + exclusions are still cleared.
    const fakeApi = {
      isDestroyed: () => false,
      setServerSideSelectionState: harness.setServerSideSelectionState,
      deselectAll: harness.deselectAll,
      onFilterChanged: harness.onFilterChanged,
    };
    addColumnFilter(fakeApi, {
      columnId: "gui_step_count",
      filterType: "text",
      filterOp: "equals",
      filterValue: "Passed",
    });
    expect(harness.setServerSideSelectionState).not.toHaveBeenCalled();
    expect(harness.deselectAll).not.toHaveBeenCalled();
    expect(useDevelopSelectedRowsStore.getState()).toMatchObject({
      selectAll: false,
      toggledNodes: ["r1", "r3"],
    });

    useDevelopSelectedRowsStore.setState({
      selectAll: true,
      toggledNodes: ["r2"],
    });
    addColumnFilter(fakeApi, {
      columnId: "gui_step_count",
      filterType: "text",
      filterOp: "equals",
      filterValue: "Failed",
    });
    expect(harness.setServerSideSelectionState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: [],
    });
    expect(harness.deselectAll).toHaveBeenCalledTimes(1);
    expect(useDevelopSelectedRowsStore.getState()).toMatchObject({
      selectAll: false,
      toggledNodes: [],
    });
  });
});
