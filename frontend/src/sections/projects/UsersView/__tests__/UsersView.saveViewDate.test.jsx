import React from "react";
import { HelmetProvider } from "react-helmet-async";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, render, waitFor } from "src/utils/test-utils";

const storedValues = new Map();
vi.stubGlobal("localStorage", {
  clear: () => storedValues.clear(),
  getItem: (key) => storedValues.get(key) ?? null,
  removeItem: (key) => storedValues.delete(key),
  setItem: (key, value) => storedValues.set(key, String(value)),
});

const harness = vi.hoisted(() => ({
  toolbar: [],
  getMock: vi.fn(),
  header: {
    setHeaderConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    registerGetViewConfig: vi.fn(),
  },
}));

vi.mock("ag-grid-react", async () => {
  const ReactModule = await import("react");
  const AgGridReact = ReactModule.forwardRef(function MockAgGridReact(_, ref) {
    ReactModule.useImperativeHandle(ref, () => ({ get api() { return null; } }), []);
    return <div data-testid="users-ag-grid" />;
  });
  return { AgGridReact };
});
vi.mock("src/styles/clean-data-table.css", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));
vi.mock("src/utils/axios", () => ({
  readQuery: (...args) => harness.getMock(...args),
  default: { get: (...args) => harness.getMock(...args) },
  endpoints: {
    project: {
      getUsersList: () => "/projects/users/",
      getUsersAggregateGraphData: () => "/projects/users/graph/",
    },
  },
}));
vi.mock("../common", () => ({
  getUsersColumnConfig: () => [
    { field: "user_id", headerName: "User ID" },
    { field: "last_active", headerName: "Last Active" },
  ],
  userTraceRowHeightMapping: { Short: { height: 40 } },
  buildUsersRequestFilters: (filters) => filters || [],
  userDefaultFilter: {},
}));
vi.mock("../../LLMTracing/common", () => ({
  mergeCellStyle: () => () => ({}),
}));
vi.mock("src/sections/project-detail/CompareDrawer/NoRowsOverlay", () => ({
  default: (content) => content,
}));
vi.mock("../UsersEmptyScreen", () => ({ default: () => null }));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { id: "u-1" } }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "test-workspace" }),
}));
vi.mock("src/sections/project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => harness.header,
}));
vi.mock("src/routes/hooks/use-url-state", async () => {
  const { useState } = await import("react");
  return { useUrlState: (_key, initial) => useState(initial) };
});
vi.mock("src/api/project/saved-views", () => ({
  useGetSavedViews: () => ({ data: undefined }),
  useGetWorkspaceSavedViews: () => ({ data: undefined }),
  useRefreshSavedViews: () => vi.fn(),
  classifySavedViewError: () => ({ kind: "unavailable_record" }),
  resolveExpectedRevision: vi.fn(),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
}));
vi.mock("../../LLMTracing/useLLMTracingFilters", async () => {
  const ReactModule = await import("react");
  return {
    useLLMTracingFilters: (defaultFilters, defaultDateFilter) => {
      const [filters, setFilters] = ReactModule.useState(defaultFilters);
      const [dateFilter, setDateFilter] =
        ReactModule.useState(defaultDateFilter);
      return {
        validatedFilters: [],
        filters,
        setFilters,
        dateFilter,
        setDateFilter,
      };
    },
  };
});
vi.mock("../../LLMTracing/useCursorAttributeInventory", () => ({
  useCursorAttributeInventory: () => ({
    attributes: [],
    inventoryControlProps: {},
  }),
}));
vi.mock("../../LLMTracing/ObserveToolbar", () => ({
  default: (props) => {
    harness.toolbar.push(props);
    return null;
  },
}));
vi.mock("../../LLMTracing/FilterChips", () => ({ default: () => null }));
vi.mock("../../LLMTracing/CustomColumnDialog", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown",
  () => ({ default: () => null }),
);

import UsersView from "../UsersView";

const DEC_1_5 = {
  dateOption: "Custom",
  dateFilter: ["2026-12-01 00:00:00", "2026-12-05 23:59:59"],
};
const DEC_10_15 = {
  dateOption: "Custom",
  dateFilter: ["2026-12-10 00:00:00", "2026-12-15 23:59:59"],
};

const lastToolbar = () => harness.toolbar.at(-1);

beforeEach(() => {
  harness.toolbar = [];
  storedValues.clear();
  harness.getMock.mockResolvedValue({
    data: {
      result: {
        table: [],
        total_count: 0,
        count_is_lower_bound: false,
        total_count_is_lower_bound: false,
        has_more: false,
      },
    },
  });
});

describe("UsersView saved view custom date range dirty check", () => {
  it("marks view modified when switching custom date bounds and resets when restored", async () => {
    render(
      <HelmetProvider>
        <UsersView
          observeId="project-1"
          activeViewConfig={{
            display: { dateFilter: DEC_1_5 },
            extra_filters: [],
          }}
        />
      </HelmetProvider>,
    );
    await waitFor(() =>
      expect(lastToolbar()?.dateFilter?.dateFilter).toEqual(DEC_1_5.dateFilter),
    );
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(false));

    act(() => lastToolbar().setDateFilter(DEC_10_15));
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(true));

    act(() => lastToolbar().setDateFilter(DEC_1_5));
    await waitFor(() =>
      expect(lastToolbar()?.dateFilter?.dateFilter).toEqual(DEC_1_5.dateFilter),
    );
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(false));
  });

  it("keeps legacy option-only Custom baseline clean", async () => {
    render(
      <HelmetProvider>
        <UsersView
          observeId="project-1"
          activeViewConfig={{
            display: { dateFilter: { dateOption: "Custom" } },
            extra_filters: [],
          }}
        />
      </HelmetProvider>,
    );
    await waitFor(() =>
      expect(lastToolbar()?.dateFilter?.dateOption).toBe("Custom"),
    );
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(false));

    act(() => lastToolbar().setDateFilter(DEC_10_15));
    await waitFor(() =>
      expect(lastToolbar()?.dateFilter?.dateFilter).toEqual(
        DEC_10_15.dateFilter,
      ),
    );
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(false));
  });
});
