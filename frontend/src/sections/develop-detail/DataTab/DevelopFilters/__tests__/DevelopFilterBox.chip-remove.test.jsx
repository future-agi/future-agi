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
  default: () => null,
}));

import DevelopFilterBox from "../DevelopFilterBox";

afterEach(() => {
  cleanup();
  useDevelopFilterStore.getState().resetFilters();
  useDevelopSelectedRowsStore.setState({ selectAll: false, toggledNodes: [] });
  harness.filterChipsProps = null;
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
});
