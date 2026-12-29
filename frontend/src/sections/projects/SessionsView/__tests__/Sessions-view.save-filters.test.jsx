import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { combineGraphFilters } from "src/sections/projects/LLMTracing/GraphSection/graphFilterUtils";
import SessionsView from "../Sessions-view";

// The Sessions page's filter chips save, as the Trace page's do: Save keeps
// the filters for this project in this browser (or in the open saved view),
// hides the strip until they change, and they come back on the next visit.

const harness = vi.hoisted(() => ({
  user: { id: "user-a" },
  toolbar: [],
  chips: [],
  compareGraph: [],
  getViewConfig: null,
  toast: vi.fn(),
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn((fn) => {
      harness.getViewConfig = fn;
    }),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: harness.toast,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin", user: harness.user }),
}));
vi.mock("react-helmet-async", () => ({ Helmet: () => null }));
vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
  useParams: () => ({ observeId: "project-1" }),
}));
vi.mock("src/routes/hooks/use-url-state", async () => {
  const ReactModule = await import("react");
  return {
    useUrlState: (_key, defaultValue) => ReactModule.useState(defaultValue),
  };
});
vi.mock("src/sections/project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => harness.observeHeader,
}));
vi.mock("src/sections/projects/LLMTracing/useLLMTracingFilters", async () => {
  const ReactModule = await import("react");
  return {
    useLLMTracingFilters: (defaultFilters, defaultDateFilter) => {
      const [filters, setFilters] = ReactModule.useState(defaultFilters);
      const [dateFilter, setDateFilter] =
        ReactModule.useState(defaultDateFilter);
      return {
        filters,
        setFilters,
        validatedFilters: [],
        dateFilter,
        setDateFilter,
      };
    },
  };
});
vi.mock("src/sections/projects/LLMTracing/ObserveToolbar", () => ({
  default: (props) => {
    harness.toolbar.push(props);
    return null;
  },
}));
vi.mock("src/sections/projects/LLMTracing/FilterChips", () => ({
  default: (props) => {
    harness.chips.push(props);
    return null;
  },
}));
vi.mock(
  "src/sections/projects/LLMTracing/GraphSection/CompareGraphPair",
  () => ({
    default: (props) => {
      harness.compareGraph.push(props);
      return null;
    },
  }),
);
vi.mock("src/sections/projects/LLMTracing/SelectAllBanner", () => ({
  default: () => null,
}));
vi.mock("src/sections/projects/LLMTracing/CustomColumnDialog", () => ({
  default: () => null,
}));
vi.mock("../Session-grid", () => ({ default: () => null }));
vi.mock(
  "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown",
  () => ({ default: () => null }),
);
vi.mock("src/sections/projects/UsersView/useProjectFilterField", () => ({
  default: () => null,
}));
vi.mock("src/sections/projects/LLMTracing/useCursorAttributeInventory", () => ({
  useCursorAttributeInventory: () => ({ data: [] }),
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));
vi.mock("src/sections/projects/SessionsView/ReplaySessions/store", () => ({
  useReplaySessionsStoreShallow: (selector) =>
    selector({
      openReplaySessionDrawer: {},
      setIsReplayDrawerCollapsed: vi.fn(),
      setCreatedReplay: vi.fn(),
      setReplayType: vi.fn(),
      setOpenReplaySessionDrawer: vi.fn(),
    }),
  useSessionsGridStore: Object.assign(
    (selector) => selector({ toggledNodes: [], setToggledNodes: vi.fn() }),
    { getState: () => ({ setToggledNodes: vi.fn() }) },
  ),
  useSessionsGridStoreShallow: (selector) =>
    selector({ toggledNodes: [], selectAll: false, setToggledNodes: vi.fn() }),
}));
vi.mock("src/sections/simulate/environments/evidence/ObserveHandoff", () => ({
  default: () => null,
}));
vi.mock("src/api/project/replay-sessions", () => ({
  useCreateReplaySessions: () => ({ mutate: vi.fn(), isPending: false }),
}));
vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useCreateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateSavedView: () => ({ mutate: vi.fn() }),
  useUpdateWorkspaceSavedView: () => ({ mutate: vi.fn() }),
  useGetSavedViews: () => ({ data: { custom_views: [] } }),
}));

const KEY = "observe-sessions-filters-user-a-workspace-1-project-1";
const COST = {
  column_id: "total_cost",
  filter_config: {
    filter_type: "number",
    filter_op: "greater_than",
    filter_value: 0.05,
    col_type: "SYSTEM_METRIC",
  },
};

const renderView = () =>
  render(
    <QueryClientProvider
      client={
        new QueryClient({ defaultOptions: { queries: { retry: false } } })
      }
    >
      <React.Suspense fallback={null}>
        <SessionsView />
      </React.Suspense>
    </QueryClientProvider>,
  );
const lastToolbar = () => harness.toolbar.at(-1);
const lastChips = () => harness.chips.at(-1);
const lastCompareGraph = () => harness.compareGraph.at(-1);

beforeEach(() => {
  harness.toolbar = [];
  harness.chips = [];
  harness.compareGraph = [];
  harness.getViewConfig = null;
  harness.observeHeader.activeViewConfig = null;
  harness.toast.mockReset();
  localStorage.clear();
});

describe("the chart over the Sessions list", () => {
  const TOPIC = "want:0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e";

  it("is of the topic the list is opened on", async () => {
    window.history.replaceState({}, "", `/?topic=${TOPIC}`);
    try {
      render(
        <QueryClientProvider client={new QueryClient()}>
          <MemoryRouter initialEntries={[`/?topic=${TOPIC}`]}>
            <React.Suspense fallback={null}>
              <SessionsView />
            </React.Suspense>
          </MemoryRouter>
        </QueryClientProvider>,
      );
      await waitFor(() => expect(lastCompareGraph()?.topic).toBe(TOPIC));
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("is of every session without one", async () => {
    renderView();
    await waitFor(() => expect(lastCompareGraph()).toBeDefined());
    expect(lastCompareGraph().topic).toBeUndefined();
  });

  it("passes extra and compare filters once without duplicating them into base filters", async () => {
    const SESSION_FILTER = {
      column_id: "session_id",
      property_id: "system_attribute:sessions:session",
      filter_config: {
        filter_type: "text",
        filter_op: "in",
        filter_value: ["08cf98ec-fee1-5a21-bd18-fd4bc300cf39"],
        col_type: "SYSTEM_METRIC",
      },
    };
    renderView();
    await waitFor(() => expect(lastToolbar()).toBeDefined());

    act(() => lastToolbar().onApplyExtraFilters([SESSION_FILTER]));
    await waitFor(() =>
      expect(lastCompareGraph().primaryExtraFilters).toEqual([SESSION_FILTER]),
    );
    expect(lastCompareGraph().primaryFilters).toEqual([]);
    const primaryCombined = combineGraphFilters({
      filters: lastCompareGraph().primaryFilters,
      extraFilters: lastCompareGraph().primaryExtraFilters,
      dateFilter: lastCompareGraph().primaryDateFilter,
    });
    expect(
      primaryCombined.filter((item) => item.column_id === "session_id"),
    ).toEqual([SESSION_FILTER]);

    act(() => lastToolbar().onCompareToggle());
    act(() => lastCompareGraph().onCompareFilterToggle());
    await waitFor(() => expect(lastToolbar().isCompareActive).toBe(true));
    act(() => lastToolbar().onApplyCompareExtraFilters([COST]));
    await waitFor(() =>
      expect(lastCompareGraph().compareExtraFilters).toEqual([COST]),
    );
    expect(lastCompareGraph().compareFilters).toEqual([]);
    const compareCombined = combineGraphFilters({
      filters: lastCompareGraph().compareFilters,
      extraFilters: lastCompareGraph().compareExtraFilters,
      dateFilter: lastCompareGraph().compareDateFilter,
    });
    expect(
      compareCombined.filter((item) => item.column_id === "total_cost"),
    ).toEqual([COST]);
  });
});

describe("Sessions filter chips", () => {
  it("save the filters for this project and hide until they change", async () => {
    renderView();
    await waitFor(() => expect(lastToolbar()).toBeDefined());
    act(() => lastToolbar().onApplyExtraFilters([COST]));
    await waitFor(() => expect(lastChips().extraFilters).toHaveLength(1));
    expect(lastChips().onSave).toEqual(expect.any(Function));
    act(() => lastChips().onSave());
    const saved = JSON.parse(localStorage.getItem(KEY));
    expect(saved.extra_filters).toEqual([COST]);
    expect(harness.toast).toHaveBeenCalledWith("Filters saved", {
      variant: "success",
    });
    await waitFor(() => expect(lastChips().extraFilters).toHaveLength(0));
    expect(lastToolbar().hasActiveFilter).toBe(true);
  });

  it("restore saved filters on the next visit", async () => {
    localStorage.setItem(KEY, JSON.stringify({ extra_filters: [COST] }));
    renderView();
    await waitFor(() => expect(lastToolbar()?.hasActiveFilter).toBe(true));
    // Restored filters are saved ones: the strip stays hidden.
    expect(lastChips().extraFilters).toHaveLength(0);
  });

  it("forget saved filters on Clear", async () => {
    localStorage.setItem(KEY, JSON.stringify({ extra_filters: [COST] }));
    renderView();
    await waitFor(() => expect(lastToolbar()?.hasActiveFilter).toBe(true));
    act(() => lastChips().onClearAll());
    expect(localStorage.getItem(KEY)).toBeNull();
    await waitFor(() => expect(lastToolbar().hasActiveFilter).toBe(false));
  });
});

describe("Sessions opened from a link", () => {
  const SCORED = {
    column_id: "label-1",
    display_name: "Resolved",
    filter_config: {
      filter_type: "score",
      filter_op: "equals",
      filter_value: { source_type: "trace_session" },
      col_type: "ANNOTATION",
    },
  };
  const openWith = (value) =>
    window.history.replaceState(
      {},
      "",
      `/dashboard/observe/project-1/sessions?observeLinkFilter=${encodeURIComponent(value)}`,
    );
  afterEach(() => window.history.replaceState({}, "", "/"));

  it("lists what the link asks for from the first request on, shown as a chip", async () => {
    localStorage.setItem(KEY, JSON.stringify({ extra_filters: [COST] }));
    openWith(JSON.stringify([SCORED]));
    renderView();
    await waitFor(() => expect(lastToolbar()).toBeDefined());
    expect(harness.toolbar.every((props) => props.hasActiveFilter)).toBe(true);
    expect(lastChips().extraFilters).toEqual([
      { ...SCORED, id: "observe-link-0" },
    ]);
    // What this browser saved for the project is still there next time.
    expect(JSON.parse(localStorage.getItem(KEY)).extra_filters).toEqual([COST]);
  });

  it("keeps the saved filters when the link cannot be read", async () => {
    localStorage.setItem(KEY, JSON.stringify({ extra_filters: [COST] }));
    openWith("[not json");
    renderView();
    await waitFor(() => expect(lastToolbar()?.hasActiveFilter).toBe(true));
    expect(lastChips().extraFilters).toHaveLength(0);
  });
});

describe("Sessions saved-view compare persistence", () => {
  const COMPARE_DATE = {
    dateOption: "Custom",
    dateFilter: ["2026-10-01 00:00:00", "2026-10-07 23:59:59"],
  };

  it("persists compare_date_filter and compare_extra_filters only when compare is active", async () => {
    renderView();
    await waitFor(() => expect(lastCompareGraph()).toBeDefined());

    const offConfig = harness.getViewConfig();
    expect(offConfig.display.showCompare).toBe(false);
    expect(offConfig.compare_date_filter).toBeUndefined();
    expect(offConfig.compare_extra_filters).toBeUndefined();

    act(() => lastToolbar().onCompareToggle());
    act(() => lastCompareGraph().onCompareDateFilterChange(COMPARE_DATE));
    act(() => lastCompareGraph().onCompareFilterToggle());
    await waitFor(() => expect(lastToolbar().isCompareActive).toBe(true));
    act(() => lastToolbar().onApplyCompareExtraFilters([COST]));

    await waitFor(() =>
      expect(lastCompareGraph().compareExtraFilters).toEqual([COST]),
    );
    const onConfig = harness.getViewConfig();
    expect(onConfig.display.showCompare).toBe(true);
    expect(onConfig.compare_date_filter).toEqual(COMPARE_DATE);
    expect(onConfig.compare_extra_filters).toEqual([COST]);
  });

  it("restores compare state and re-resolves preset compare_date_filter from activeViewConfig", async () => {
    harness.observeHeader.activeViewConfig = {
      display: {
        showCompare: true,
        dateFilter: { dateOption: "7D", dateFilter: ["2020-01-01 00:00:00", "2020-01-08 00:00:00"] },
      },
      extra_filters: [],
      compare_date_filter: {
        dateOption: "30D",
        dateFilter: ["2020-01-01 00:00:00", "2020-01-31 00:00:00"],
      },
      compare_extra_filters: [COST],
    };

    renderView();
    await waitFor(() => expect(lastCompareGraph()?.showCompare).toBe(true));
    expect(lastCompareGraph().compareDateFilter.dateOption).toBe("30D");
    expect(lastCompareGraph().compareDateFilter.dateFilter[0]).not.toBe(
      "2020-01-01 00:00:00",
    );
    expect(lastCompareGraph().compareExtraFilters).toEqual([COST]);
    await waitFor(() => expect(lastToolbar().canSaveView).toBe(false));
  });

  it("marks canSaveView dirty when compare date or compare filters change on a saved view", async () => {
    harness.observeHeader.activeViewConfig = {
      display: {
        showCompare: true,
        dateFilter: { dateOption: "7D", dateFilter: ["2026-10-01 00:00:00", "2026-10-08 00:00:00"] },
      },
      extra_filters: [],
      compare_date_filter: COMPARE_DATE,
      compare_extra_filters: [],
    };

    renderView();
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
    harness.observeHeader.activeViewConfig = {
      display: { showCompare: true },
      extra_filters: [],
      compare_date_filter: COMPARE_DATE,
      compare_extra_filters: [COST],
    };

    const { rerender } = renderView();
    await waitFor(() =>
      expect(lastCompareGraph()?.compareExtraFilters).toEqual([COST]),
    );

    harness.observeHeader.activeViewConfig = null;
    rerender(
      <QueryClientProvider
        client={
          new QueryClient({ defaultOptions: { queries: { retry: false } } })
        }
      >
        <React.Suspense fallback={null}>
          <SessionsView />
        </React.Suspense>
      </QueryClientProvider>,
    );

    await waitFor(() =>
      expect(lastCompareGraph().compareExtraFilters).toEqual([]),
    );
    expect(lastCompareGraph().compareDateFilter.dateOption).not.toBe("Custom");
  });

  it("isolates saved filters and display layout across users and ignores ownerless legacy keys", async () => {
    localStorage.setItem(
      "observe-sessions-filters-project-1",
      JSON.stringify({ extra_filters: [COST] }),
    );
    localStorage.setItem(
      "observe-sessions-filters-user-a-workspace-1-project-1",
      JSON.stringify({ extra_filters: [COST] }),
    );
    localStorage.setItem(
      "observe-sessions-display-project-1",
      JSON.stringify({ visibleColumns: { first_message: false } }),
    );
    localStorage.setItem(
      "observe-sessions-display-user-a-workspace-1-project-1",
      JSON.stringify({ visibleColumns: { first_message: false } }),
    );

    harness.user = { id: "user-b" };
    try {
      renderView();
      await waitFor(() => expect(harness.chips.length).toBeGreaterThan(0));
      expect(harness.chips.at(-1).extraFilters).toEqual([]);

      act(() => lastToolbar().onApplyExtraFilters([COST]));
      await waitFor(() => expect(harness.chips.at(-1).extraFilters).toHaveLength(1));
      expect(harness.chips.at(-1).onSave).toBeDefined();
      act(() => harness.chips.at(-1).onSave());

      expect(
        JSON.parse(
          localStorage.getItem(
            "observe-sessions-filters-user-b-workspace-1-project-1",
          ),
        ),
      ).toEqual({ extra_filters: [COST] });
      expect(
        localStorage.getItem(
          "observe-sessions-display-user-b-workspace-1-project-1",
        ),
      ).not.toBeNull();
    } finally {
      harness.user = { id: "user-a" };
    }
  });

  it("does not write a literal null storage key before user identity resolves", async () => {
    harness.user = {};
    try {
      renderView();
      await waitFor(() => expect(harness.chips.length).toBeGreaterThan(0));
      expect(harness.chips.at(-1).onSave).toBeUndefined();
      expect(localStorage.getItem("null")).toBeNull();
    } finally {
      harness.user = { id: "user-a" };
    }
  });
});
