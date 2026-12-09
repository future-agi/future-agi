/* eslint-disable react/prop-types */
import React from "react";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import LLMTracingView from "../LLMTracingView";

// The trace list toolbar's Bookmarked toggle narrows the trace list to
// bookmarked traces: the trace grids are asked with `bookmarkedOnly` (TraceGrid
// turns it into the list request's `bookmarked: true`), a removable
// "Bookmarked" chip joins the filter chips, and removing it drops the filter.
// It is a list-only query param, never a row in the shared filters.
// Harness from the Trace and Spans toggle test, with the real FilterChips.

const harness = vi.hoisted(() => ({
  grids: { trace: null, spans: null },
  compareGrids: { trace: null, spans: null },
  selectedTab: "trace",
  selectedGraph: "primary",
  showCompare: false,
  attributes: [],
  dashboardFilterValues: [],
  emptyFilters: [],
  inventoryControlProps: {},
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
  projectDetail: { source: "observe" },
  replayState: {
    openReplaySessionDrawer: {},
    setIsReplayDrawerCollapsed: vi.fn(),
    setCreatedReplay: vi.fn(),
    setReplayType: vi.fn(),
    setOpenReplaySessionDrawer: vi.fn(),
  },
  testDetailState: { setTestDetailDrawerOpen: vi.fn() },
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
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
    useUrlState: (key, defaultValue) =>
      ReactModule.useState(
        {
          selectedTab: harness.selectedTab,
          selectedGraph: harness.selectedGraph,
          showCompare: harness.showCompare,
        }[key] ?? defaultValue,
      ),
  };
});

vi.mock("src/sections/project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => harness.observeHeader,
}));

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: harness.projectDetail }),
}));

vi.mock("../useLLMTracingFilters", async () => {
  const ReactModule = await import("react");
  return {
    useLLMTracingFilters: (defaultFilters, defaultDateFilter) => {
      const [filters, setFilters] = ReactModule.useState(defaultFilters);
      const [dateFilter, setDateFilter] =
        ReactModule.useState(defaultDateFilter);
      return {
        filters,
        setFilters,
        validatedFilters: harness.emptyFilters,
        dateFilter,
        setDateFilter,
      };
    },
  };
});

vi.mock("../states", async () => {
  const ReactModule = await import("react");
  const llmState = {
    resetStates: vi.fn(),
    viewMode: "graph",
    setViewMode: vi.fn(),
  };
  const gridState = {
    toggledNodes: [],
    selectAll: false,
    totalRowCount: 0,
    totalRowCountLowerBound: 0,
    totalRowCountIsLowerBound: false,
  };
  const subscribe = () => () => {};
  const getSnapshot = () => gridState;
  const useGrid = (selector) =>
    selector(
      ReactModule.useSyncExternalStore(subscribe, getSnapshot, getSnapshot),
    );
  return {
    resetSpanGridStore: vi.fn(),
    resetTraceGridStore: vi.fn(),
    useLLMTracingStoreShallow: (selector) => selector(llmState),
    useTraceGridStoreShallow: useGrid,
    useSpanGridStoreShallow: useGrid,
  };
});

// Record both graph populations so toolbar actions can be checked for isolation.
vi.mock("../TraceGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((props, _ref) => {
      if (props.compareType === "primary") harness.grids.trace = props;
      if (props.compareType === "compare") harness.compareGrids.trace = props;
      return null;
    }),
  };
});

vi.mock("../SpanGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((props, _ref) => {
      if (props.compareType === "primary") harness.grids.spans = props;
      if (props.compareType === "compare") harness.compareGrids.spans = props;
      return null;
    }),
  };
});

// Keep the real toolbar. Only unrelated expensive panels are stubbed.
vi.mock("../DisplayPanel", () => ({ default: () => null }));
vi.mock("../TraceFilterPanel", () => ({
  default: ({ open, onClear }) =>
    open ? <button onClick={onClear}>Clear all</button> : null,
}));
vi.mock("../BulkActionsBar", () => ({ default: () => null }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAnnotationQueuesList: () => ({ data: { results: [] }, isLoading: false }),
  useAddQueueItems: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/sections/annotations/queues/create-queue-drawer", () => ({
  default: () => null,
}));

vi.mock("src/sections/test-detail/states", () => ({
  useTestDetailSideDrawerStoreShallow: (selector) =>
    selector(harness.testDetailState),
}));

vi.mock("src/sections/projects/UsersView/useProjectFilterField", () => ({
  default: () => null,
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardFilterValues: () => ({ data: harness.dashboardFilterValues }),
}));

vi.mock("../useCursorAttributeInventory", () => ({
  useCursorAttributeInventory: () => ({
    attributes: harness.attributes,
    inventoryControlProps: harness.inventoryControlProps,
  }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => ({ currentWorkspaceId: "workspace-1" }),
}));

vi.mock("src/api/project/agent-graph", () => ({
  useAgentGraph: () => ({
    data: undefined,
    isLoading: false,
    isError: false,
    pollingPaused: false,
  }),
}));

vi.mock("src/sections/projects/SessionsView/ReplaySessions/store", () => ({
  useReplaySessionsStoreShallow: (selector) => selector(harness.replayState),
  useSessionsGridStore: { getState: () => ({ setToggledNodes: vi.fn() }) },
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

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  endpoints: {
    project: {
      addAnnotationValuesForSpan: () => "/annotations/values/",
      getSpanGraphData: () => "/spans/graph/",
      getTrace: () => "/traces/detail/",
      getTraceGraphData: () => "/traces/graph/",
      updateProjectColumnVisibility: () => "/projects/columns/",
    },
  },
}));

vi.mock("../GraphSection/PrimaryGraph", () => ({
  default: ({ graphLabel, onFilterToggle }) =>
    onFilterToggle ? (
      <button onClick={onFilterToggle}>
        {graphLabel === "Compare Graph"
          ? "Comparison filters"
          : "Primary filters"}
      </button>
    ) : null,
}));
vi.mock("../GraphSection/AgentGraph", () => ({ default: () => null }));
vi.mock("../GraphSection/AgentPath", () => ({ default: () => null }));
vi.mock("../SelectAllBanner", () => ({ default: () => null }));
vi.mock("../TracingControls", () => ({ default: () => null }));
vi.mock("../CustomColumnDialog", () => ({ default: () => null }));

vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/traceDetail/AddTagsPopover", () => ({
  default: () => null,
}));
vi.mock("src/components/traceDetailDrawer/addToDataset/add-dataset", () => ({
  default: () => null,
}));
vi.mock("src/components/traceDetailDrawer/AnnotateDrawer", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown",
  () => ({ default: () => null }),
);

let queryClient;
beforeEach(() => {
  window.localStorage.clear();
  window.history.replaceState({}, "", "/?tab=traces&selectedTab=trace");
  harness.grids = { trace: null, spans: null };
  harness.compareGrids = { trace: null, spans: null };
  harness.selectedTab = "trace";
  harness.selectedGraph = "primary";
  harness.showCompare = false;
});
afterEach(() => {
  cleanup();
  queryClient?.clear();
  vi.useRealTimers();
});

async function mountView() {
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  await act(async () => {
    render(
      <QueryClientProvider client={queryClient}>
        <React.Suspense fallback={<div>Loading</div>}>
          <LLMTracingView />
        </React.Suspense>
      </QueryClientProvider>,
    );
  });
  await waitFor(() => expect(screen.queryByText("Loading")).toBeNull());
}

const bookmarkedToggle = (pressed) =>
  screen.getByRole("button", { name: "Bookmarked", pressed });
const bookmarkedChip = () =>
  document.querySelector("[data-filter-chip-column='bookmarked']");

describe("LLMTracingView Bookmarked filter", () => {
  it("narrows the trace list to bookmarked traces and shows a removable chip", async () => {
    await mountView();
    await waitFor(() => expect(harness.grids.trace?.enabled).toBe(true));
    expect(harness.grids.trace.bookmarkedOnly).toBeFalsy();
    expect(bookmarkedChip()).toBeNull();

    fireEvent.click(bookmarkedToggle(false));

    await waitFor(() => expect(harness.grids.trace.bookmarkedOnly).toBe(true));
    expect(bookmarkedToggle(true)).toBeInTheDocument();
    expect(bookmarkedChip()).not.toBeNull();
    expect(
      within(bookmarkedChip()).getByText("Bookmarked"),
    ).toBeInTheDocument();
    // A list-only query param: never one of the shared filter rows.
    expect(
      harness.grids.trace.extraFilters.some((filter) =>
        JSON.stringify(filter).includes("bookmark"),
      ),
    ).toBe(false);

    fireEvent.click(within(bookmarkedChip()).getByTestId("CancelIcon"));

    await waitFor(() => expect(harness.grids.trace.bookmarkedOnly).toBe(false));
    expect(bookmarkedChip()).toBeNull();
    expect(bookmarkedToggle(false)).toBeInTheDocument();
  });

  it("turns the filter off again from the toolbar", async () => {
    await mountView();
    await waitFor(() => expect(harness.grids.trace?.enabled).toBe(true));

    fireEvent.click(bookmarkedToggle(false));
    await waitFor(() => expect(harness.grids.trace.bookmarkedOnly).toBe(true));
    fireEvent.click(bookmarkedToggle(true));

    await waitFor(() => expect(harness.grids.trace.bookmarkedOnly).toBe(false));
    expect(bookmarkedChip()).toBeNull();
  });

  it("offers no Bookmarked toggle on the Spans view", async () => {
    harness.selectedTab = "spans";
    window.history.replaceState({}, "", "/?tab=traces&selectedTab=spans");
    await mountView();
    await waitFor(() => expect(harness.grids.spans?.enabled).toBe(true));

    expect(
      screen.queryByRole("button", { name: "Bookmarked" }),
    ).not.toBeInTheDocument();
  });
});
