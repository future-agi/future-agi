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
  compareGraph: [],
  getViewConfig: null,
  header: {
    activeViewConfig: null,
    setHeaderConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    registerGetViewConfig: vi.fn((fn) => {
      harness.getViewConfig = fn;
    }),
  },
}));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useParams: () => ({ observeId: "project-1" }),
  useLocation: () => ({
    pathname: "/dashboard/observe/project-1/users",
    search: "",
  }),
  useNavigate: () => vi.fn(),
}));
vi.mock("src/styles/clean-data-table.css", () => ({}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));
vi.mock("src/utils/axios", () => ({
  readQuery: vi.fn(),
  default: { get: vi.fn() },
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
vi.mock("../UsersGrid", () => ({ default: () => null }));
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
vi.mock("../../LLMTracing/CustomColumnDialog", () => ({ default: () => null }));
vi.mock(
  "../../LLMTracing/GraphSection/CompareGraphPair",
  () => ({
    default: (props) => {
      harness.compareGraph.push(props);
      return null;
    },
  }),
);
vi.mock(
  "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown",
  () => ({ default: () => null }),
);
vi.mock("src/sections/insights-hub/OpenTopicsButton", () => ({
  default: () => null,
}));

import UsersView from "../UsersView";

const USER_FILTER = {
  column_id: "total_cost",
  filter_config: {
    filter_type: "number",
    filter_op: "greater_than",
    filter_value: 0.1,
    col_type: "SYSTEM_METRIC",
  },
};

const COMPARE_DATE = {
  dateOption: "Custom",
  dateFilter: ["2026-10-01 00:00:00", "2026-10-07 23:59:59"],
};

const lastToolbar = () => harness.toolbar.at(-1);
const lastCompareGraph = () => harness.compareGraph.at(-1);

const renderUsers = () =>
  render(
    <HelmetProvider>
      <React.Suspense fallback={null}>
        <UsersView />
      </React.Suspense>
    </HelmetProvider>,
  );

describe("UsersView saved-view compare persistence", () => {
  beforeEach(() => {
    harness.toolbar = [];
    harness.compareGraph = [];
    harness.getViewConfig = null;
    harness.header.activeViewConfig = null;
    storedValues.clear();
  });

  it("includes showCompare and compare filters/date in getConfig only when compare is active", async () => {
    renderUsers();
    await waitFor(() => expect(lastCompareGraph()).toBeDefined());

    const offConfig = harness.getViewConfig();
    expect(offConfig.display.showCompare).toBe(false);
    expect(offConfig.compare_date_filter).toBeUndefined();
    expect(offConfig.compare_extra_filters).toBeUndefined();

    act(() => lastToolbar().onCompareToggle());
    act(() => lastCompareGraph().onCompareDateFilterChange(COMPARE_DATE));
    act(() => lastCompareGraph().onCompareFilterToggle());
    await waitFor(() => expect(lastToolbar().isCompareActive).toBe(true));
    act(() => lastToolbar().onApplyCompareExtraFilters([USER_FILTER]));

    await waitFor(() =>
      expect(lastCompareGraph().compareExtraFilters).toEqual([USER_FILTER]),
    );
    const onConfig = harness.getViewConfig();
    expect(onConfig.display.showCompare).toBe(true);
    expect(onConfig.compare_date_filter).toEqual(COMPARE_DATE);
    expect(onConfig.compare_extra_filters).toEqual([USER_FILTER]);
  });

  it("restores compare state and re-resolves preset compare_date_filter from activeViewConfig", async () => {
    harness.header.activeViewConfig = {
      display: {
        showCompare: true,
        dateFilter: {
          dateOption: "7D",
          dateFilter: ["2020-01-01 00:00:00", "2020-01-08 00:00:00"],
        },
      },
      extra_filters: [],
      compare_date_filter: {
        dateOption: "30D",
        dateFilter: ["2020-01-01 00:00:00", "2020-01-31 00:00:00"],
      },
      compare_extra_filters: [USER_FILTER],
    };

    renderUsers();
    await waitFor(() => expect(lastCompareGraph()?.showCompare).toBe(true));
    expect(lastCompareGraph().compareDateFilter.dateOption).toBe("30D");
    expect(lastCompareGraph().compareDateFilter.dateFilter[0]).not.toBe(
      "2020-01-01 00:00:00",
    );
    expect(lastCompareGraph().compareExtraFilters).toEqual([USER_FILTER]);
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(false));
  });

  it("marks canSaveView dirty when compare state changes on a saved view", async () => {
    harness.header.activeViewConfig = {
      display: {
        showCompare: true,
        dateFilter: {
          dateOption: "7D",
          dateFilter: ["2026-10-01 00:00:00", "2026-10-08 00:00:00"],
        },
      },
      extra_filters: [],
      compare_date_filter: COMPARE_DATE,
      compare_extra_filters: [],
    };

    renderUsers();
    await waitFor(() => expect(lastCompareGraph()?.showCompare).toBe(true));
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(false));

    act(() =>
      lastCompareGraph().onCompareDateFilterChange({
        dateOption: "Custom",
        dateFilter: ["2026-09-01 00:00:00", "2026-09-07 23:59:59"],
      }),
    );
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(true));
  });

  it("resets compare state when switching back to the default tab", async () => {
    harness.header.activeViewConfig = {
      display: { showCompare: true },
      extra_filters: [],
      compare_date_filter: COMPARE_DATE,
      compare_extra_filters: [USER_FILTER],
    };

    const { rerender } = renderUsers();
    await waitFor(() => expect(lastCompareGraph()?.showCompare).toBe(true));
    expect(lastCompareGraph().compareExtraFilters).toEqual([USER_FILTER]);

    harness.header.activeViewConfig = null;
    rerender(
      <HelmetProvider>
        <React.Suspense fallback={null}>
          <UsersView />
        </React.Suspense>
      </HelmetProvider>,
    );

    await waitFor(() => expect(lastCompareGraph().showCompare).toBe(false));
    expect(lastCompareGraph().compareExtraFilters).toEqual([]);
    expect(lastCompareGraph().compareDateFilter.dateOption).not.toBe("Custom");
  });
});
