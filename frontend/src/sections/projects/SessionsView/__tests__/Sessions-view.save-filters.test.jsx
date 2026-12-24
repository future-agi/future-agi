import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";
import SessionsView from "../Sessions-view";

// The Sessions page's filter chips save, as the Trace page's do: Save keeps
// the filters for this project in this browser (or in the open saved view),
// hides the strip until they change, and they come back on the next visit.

const harness = vi.hoisted(() => ({
  toolbar: [],
  chips: [],
  charts: [],
  toast: vi.fn(),
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: harness.toast,
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin", user: {} }),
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
      harness.charts.push(props);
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

const KEY = "observe-sessions-filters-project-1";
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

beforeEach(() => {
  harness.toolbar = [];
  harness.chips = [];
  harness.charts = [];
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
      await waitFor(() => expect(harness.charts.at(-1)?.topic).toBe(TOPIC));
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });

  it("is of every session without one", async () => {
    renderView();
    await waitFor(() => expect(harness.charts.at(-1)).toBeDefined());
    expect(harness.charts.at(-1).topic).toBeUndefined();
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
