import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { OBSERVE_PAGE_CHANGED_EVENT } from "../../observeEvents";
import LLMTracingView from "../LLMTracingView";

const harness = vi.hoisted(() => ({
  emptyFilters: [],
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
  selectAllBannerProps: [],
  toolbarProps: null,
  addTagsProps: null,
  addDatasetProps: null,
  deleteDialogProps: null,
  llmTracingState: {},
  params: { observeId: "project-1" },
  projectDetail: { source: "observe" },
  replayState: {
    openReplaySessionDrawer: {},
    setIsReplayDrawerCollapsed: vi.fn(),
    setCreatedReplay: vi.fn(),
    setReplayType: vi.fn(),
    setOpenReplaySessionDrawer: vi.fn(),
  },
  selectedTab: "trace",
  testDetailState: { setTestDetailDrawerOpen: vi.fn() },
  traceGridApi: null,
  spanGridApi: null,
  traceGridState: {
    toggledNodes: [],
    selectAll: false,
    totalRowCount: 0,
    totalRowCountLowerBound: 0,
    totalRowCountIsLowerBound: false,
  },
  spanGridState: {
    toggledNodes: [],
    selectAll: false,
    totalRowCount: 0,
    totalRowCountLowerBound: 0,
    totalRowCountIsLowerBound: false,
  },
  user: {},
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin", user: harness.user }),
}));

vi.mock("src/auth/hooks/use-auth-context", async (importOriginal) => ({
  ...(await importOriginal()),
  useSafeAuthContext: () => ({ role: "Admin" }),
}));

vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: true, canDelete: true }),
}));

vi.mock("react-helmet-async", () => ({ Helmet: () => null }));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
  useParams: () => harness.params,
}));

vi.mock("src/routes/hooks/use-url-state", async () => {
  const ReactModule = await import("react");
  return {
    useUrlState: (key, defaultValue) =>
      ReactModule.useState(
        {
          selectedTab: harness.selectedTab,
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
  const subscribe = () => () => {};
  const useTraceGrid = (selector) =>
    selector(
      ReactModule.useSyncExternalStore(
        subscribe,
        () => harness.traceGridState,
        () => harness.traceGridState,
      ),
    );
  const useSpanGrid = (selector) =>
    selector(
      ReactModule.useSyncExternalStore(
        subscribe,
        () => harness.spanGridState,
        () => harness.spanGridState,
      ),
    );
  return {
    resetSpanGridStore: vi.fn(),
    resetTraceGridStore: vi.fn(),
    useLLMTracingStoreShallow: (selector) =>
      selector({ ...llmState, ...harness.llmTracingState }),
    useTraceGridStoreShallow: useTraceGrid,
    useSpanGridStoreShallow: useSpanGrid,
  };
});

vi.mock("../TraceGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((_props, ref) => {
      ReactModule.useImperativeHandle(
        ref,
        () => ({ api: harness.traceGridApi }),
        [],
      );
      return null;
    }),
  };
});

vi.mock("../SpanGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((_props, ref) => {
      ReactModule.useImperativeHandle(
        ref,
        () => ({ api: harness.spanGridApi }),
        [],
      );
      return null;
    }),
  };
});

vi.mock("src/sections/agents/CallLogs/CallLogsGrid", async () => {
  const ReactModule = await import("react");
  return { default: ReactModule.forwardRef((_props, _ref) => null) };
});

vi.mock("../ObserveToolbar", () => ({
  default: (props) => {
    harness.toolbarProps = props;
    return null;
  },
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

vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useDashboardFilterValues: () => ({ data: [] }),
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

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  readQuery: vi.fn(),
  endpoints: {
    dashboard: { metrics: "/tracer/dashboard/metrics/" },
    project: {
      addAnnotationValuesForSpan: () => "/annotations/values/",
      getSpanGraphData: () => "/spans/graph/",
      getTrace: () => "/traces/detail/",
      getTraceGraphData: () => "/traces/graph/",
      spanAttributeKeys: () => "/traces/span-attribute-keys/",
      updateProjectColumnVisibility: () => "/projects/columns/",
    },
  },
}));

vi.mock("../GraphSection/PrimaryGraph", () => ({ default: () => null }));
vi.mock("../GraphSection/AgentGraph", () => ({ default: () => null }));
vi.mock("../GraphSection/AgentPath", () => ({ default: () => null }));
vi.mock("../SelectAllBanner", () => ({
  default: (props) => {
    harness.selectAllBannerProps.push(props);
    return null;
  },
}));
vi.mock("../FilterChips", () => ({ default: () => null }));
vi.mock("../TracingControls", () => ({ default: () => null }));
vi.mock("../CustomColumnDialog", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }) => children,
}));
vi.mock("src/components/traceDetail/AddTagsPopover", () => ({
  default: (props) => {
    harness.addTagsProps = props;
    return null;
  },
}));
vi.mock("src/components/traceDetail/DeleteTracesDialog", () => ({
  default: (props) => {
    harness.deleteDialogProps = props;
    return null;
  },
}));
vi.mock("src/components/traceDetailDrawer/addToDataset/add-dataset", () => ({
  default: (props) => {
    harness.addDatasetProps = props;
    return null;
  },
}));
vi.mock("src/components/traceDetailDrawer/AnnotateDrawer", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown",
  () => ({ default: () => null }),
);

const createPagedGridApi = (prefix) => ({
  isDestroyed: () => false,
  sizeColumnsToFit: vi.fn(),
  deselectAll: vi.fn(),
  refreshServerSide: vi.fn(),
  resetColumnState: vi.fn(),
  applyColumnState: vi.fn(),
  addEventListener: vi.fn(),
  removeEventListener: vi.fn(),
  getDisplayedRowCount: () => 26,
  getFirstDisplayedRowIndex: () => 0,
  getLastDisplayedRowIndex: () => 24,
  paginationGetCurrentPage: () => 0,
  paginationGetPageSize: () => 25,
  paginationGetTotalPages: () => 2,
  getDisplayedRowAtIndex: (index) => ({
    id: `${prefix}-${index}`,
    data:
      prefix === "trace"
        ? { trace_id: `trace-${index}`, tags: [{ name: `tag-${index}` }] }
        : { span_id: `span-${index}`, tags: [{ name: `tag-${index}` }] },
  }),
  getSelectedNodes: () =>
    Array.from({ length: 26 }, (_, index) => ({
      id: `${prefix}-${index}`,
      data:
        prefix === "trace"
          ? { trace_id: `trace-${index}`, tags: [{ name: `tag-${index}` }] }
          : { span_id: `span-${index}`, tags: [{ name: `tag-${index}` }] },
    })),
});

const renderView = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const buildElement = () => (
    <QueryClientProvider client={queryClient}>
      <React.Suspense fallback={null}>
        <LLMTracingView />
      </React.Suspense>
    </QueryClientProvider>
  );
  const result = render(buildElement());
  return { ...result, rerenderView: () => result.rerender(buildElement()) };
};

describe("LLMTracingView SelectAllBanner page-slice props", () => {
  beforeEach(() => {
    harness.selectAllBannerProps = [];
    harness.toolbarProps = null;
    harness.addTagsProps = null;
    harness.addDatasetProps = null;
    harness.deleteDialogProps = null;
    harness.projectDetail = { source: "observe" };
    harness.selectedTab = "trace";
    harness.traceGridApi = null;
    harness.spanGridApi = null;
    harness.traceGridState = {
      toggledNodes: [],
      selectAll: false,
      totalRowCount: 0,
      totalRowCountLowerBound: 0,
      totalRowCountIsLowerBound: false,
    };
    harness.spanGridState = {
      toggledNodes: [],
      selectAll: false,
      totalRowCount: 0,
      totalRowCountLowerBound: 0,
      totalRowCountIsLowerBound: false,
    };
  });

  it("passes page-sliced visibleCount, pageRowCount, and hasMore to the trace SelectAllBanner", async () => {
    harness.selectedTab = "trace";
    harness.traceGridApi = createPagedGridApi("trace");
    harness.traceGridState = {
      toggledNodes: ["trace-3"],
      selectAll: true,
      totalRowCount: 26,
      totalRowCountLowerBound: 0,
      totalRowCountIsLowerBound: false,
    };

    const { rerenderView } = renderView();
    rerenderView();

    await waitFor(() => {
      const bannerProps = harness.selectAllBannerProps.findLast(
        (p) => p.noun === "trace",
      );
      expect(bannerProps).toMatchObject({
        visible: true,
        visibleCount: 24,
        pageRowCount: 25,
        hasMore: true,
        totalMatching: 26,
      });
      expect(bannerProps.everyPageSelected).toBeFalsy();
    });
  });

  it("passes page-sliced visibleCount, pageRowCount, and hasMore to the span SelectAllBanner", async () => {
    harness.selectedTab = "spans";
    harness.spanGridApi = createPagedGridApi("span");
    harness.spanGridState = {
      toggledNodes: ["span-2"],
      selectAll: true,
      totalRowCount: 26,
      totalRowCountLowerBound: 0,
      totalRowCountIsLowerBound: false,
    };

    const { rerenderView } = renderView();
    rerenderView();

    await waitFor(() => {
      const bannerProps = harness.selectAllBannerProps.findLast(
        (p) => p.noun === "span",
      );
      expect(bannerProps).toMatchObject({
        visible: true,
        visibleCount: 24,
        pageRowCount: 25,
        hasMore: true,
        totalMatching: 26,
      });
      expect(bannerProps.everyPageSelected).toBeFalsy();
    });
  });

  it("scopes header select-all to the current page for count, tags, delete, and dataset until banner opt-in", async () => {
    harness.selectedTab = "trace";
    harness.traceGridApi = createPagedGridApi("trace");
    harness.traceGridState = {
      toggledNodes: [],
      selectAll: true,
      totalRowCount: null,
      totalRowCountLowerBound: 26,
      totalRowCountIsLowerBound: true,
    };

    const { rerenderView } = renderView();
    rerenderView();

    await waitFor(() =>
      expect(harness.toolbarProps).toMatchObject({
        selectedCount: 25,
        selectedCountIsLowerBound: false,
        allMatching: false,
      }),
    );

    const pageDeleteAction = harness.toolbarProps.bulkActions.find(
      (a) => a.id === "delete",
    );
    expect(pageDeleteAction).toMatchObject({
      label: "Delete 25 traces",
      disabled: false,
      disabledReason: null,
    });
    expect(harness.addDatasetProps).toMatchObject({ selectAll: false });
    expect(harness.addDatasetProps.selectedTraces).toHaveLength(25);
    expect(harness.addDatasetProps.selectedTraces).not.toContain("trace-25");

    const anchor = document.createElement("button");
    act(() =>
      harness.toolbarProps.onBulkAction("tags", { currentTarget: anchor }),
    );
    await waitFor(() => expect(harness.addTagsProps.open).toBe(true));
    expect(harness.addTagsProps.bulkItems).toHaveLength(25);
    expect(harness.addTagsProps.bulkItems.map((i) => i.id)).not.toContain(
      "trace-25",
    );

    act(() =>
      harness.toolbarProps.onBulkAction("delete", { currentTarget: anchor }),
    );
    await waitFor(() => expect(harness.deleteDialogProps.open).toBe(true));
    expect(harness.deleteDialogProps.traceIds).toHaveLength(25);
    expect(harness.deleteDialogProps.traceIds).not.toContain("trace-25");

    const bannerProps = harness.selectAllBannerProps.findLast(
      (p) => p.noun === "trace",
    );
    expect(bannerProps).toMatchObject({
      visible: true,
      visibleCount: 25,
      pageRowCount: 25,
      hasMore: true,
      totalMatching: 26,
      totalMatchingIsLowerBound: true,
    });
    expect(bannerProps.everyPageSelected).toBeFalsy();

    // Opting in via the banner switches selection to cross-page filter mode.
    act(() => bannerProps.onSelectAll());

    await waitFor(() =>
      expect(harness.toolbarProps).toMatchObject({
        selectedCount: 26,
        selectedCountIsLowerBound: true,
        allMatching: true,
      }),
    );
    const filterDeleteAction = harness.toolbarProps.bulkActions.find(
      (a) => a.id === "delete",
    );
    expect(filterDeleteAction.disabled).toBe(true);
    expect(filterDeleteAction.disabledReason).toMatch(/Deselect 'all'/);
    expect(harness.addDatasetProps).toMatchObject({ selectAll: true });
    expect(
      harness.selectAllBannerProps.findLast((p) => p.noun === "trace").visible,
    ).toBe(false);
  });

  it("refuses Add tags and Delete after opting into cross-page select-all", async () => {
    harness.selectedTab = "trace";
    harness.traceGridApi = createPagedGridApi("trace");
    harness.traceGridState = {
      toggledNodes: [],
      selectAll: true,
      totalRowCount: null,
      totalRowCountLowerBound: 26,
      totalRowCountIsLowerBound: true,
    };

    const { rerenderView } = renderView();
    rerenderView();
    await waitFor(() => expect(harness.toolbarProps?.selectedCount).toBe(25));
    await waitFor(() => expect(harness.addTagsProps).not.toBeNull());

    const bannerProps = harness.selectAllBannerProps.findLast(
      (p) => p.noun === "trace",
    );
    act(() => bannerProps.onSelectAll());
    await waitFor(() => expect(harness.toolbarProps?.allMatching).toBe(true));

    const anchor = document.createElement("button");
    act(() =>
      harness.toolbarProps.onBulkAction("tags", { currentTarget: anchor }),
    );
    expect(harness.addTagsProps.open).toBe(false);

    act(() =>
      harness.toolbarProps.onBulkAction("delete", { currentTarget: anchor }),
    );
    expect(harness.deleteDialogProps.open).toBe(false);
  });

  it("clears page-scoped header select-all and resets grid header state on page or page-size change", async () => {
    harness.selectedTab = "trace";
    const gridApi = createPagedGridApi("trace");
    harness.traceGridApi = gridApi;
    harness.traceGridState = {
      toggledNodes: [],
      selectAll: true,
      totalRowCount: 50,
      totalRowCountLowerBound: 0,
      totalRowCountIsLowerBound: false,
    };

    const resetEvents = vi.fn();
    window.addEventListener("observe-reset-selection", resetEvents);
    try {
      const { rerenderView } = renderView();
      rerenderView();
      await waitFor(() => expect(harness.toolbarProps?.selectedCount).toBe(25));
      await waitFor(() => expect(harness.addTagsProps).not.toBeNull());

      // Same-page refresh notifications keep the current page selection intact.
      act(() => {
        window.dispatchEvent(
          new CustomEvent(OBSERVE_PAGE_CHANGED_EVENT, { detail: { page: 1 } }),
        );
      });
      expect(gridApi.deselectAll).not.toHaveBeenCalled();
      expect(resetEvents).not.toHaveBeenCalled();

      // Navigating to page 2 clears page-scoped selection and header state.
      act(() => {
        window.dispatchEvent(
          new CustomEvent(OBSERVE_PAGE_CHANGED_EVENT, { detail: { page: 2 } }),
        );
      });
      expect(gridApi.deselectAll).toHaveBeenCalledTimes(1);
      expect(resetEvents).toHaveBeenCalledTimes(1);

      // Changing page size also clears page-scoped selection on page 1.
      act(() => {
        window.dispatchEvent(
          new CustomEvent(OBSERVE_PAGE_CHANGED_EVENT, {
            detail: { page: 1, pageSize: 50 },
          }),
        );
      });
      expect(gridApi.deselectAll).toHaveBeenCalledTimes(2);
      expect(resetEvents).toHaveBeenCalledTimes(2);
    } finally {
      window.removeEventListener("observe-reset-selection", resetEvents);
    }
  });

  it("disables Move to dataset when page-scoped header select-all has no loaded page rows", async () => {
    harness.selectedTab = "trace";
    harness.traceGridApi = {
      ...createPagedGridApi("trace"),
      getDisplayedRowCount: () => 0,
      getDisplayedRowAtIndex: () => undefined,
    };
    harness.traceGridState = {
      toggledNodes: [],
      selectAll: true,
      totalRowCount: 50,
      totalRowCountLowerBound: 0,
      totalRowCountIsLowerBound: false,
    };

    const { rerenderView } = renderView();
    rerenderView();
    await waitFor(() => expect(harness.toolbarProps).not.toBeNull());

    const datasetAction = harness.toolbarProps.bulkActions.find(
      (a) => a.id === "dataset",
    );
    expect(datasetAction.disabled).toBe(true);
    expect(datasetAction.disabledReason).toMatch(/Wait for rows to load/);
  });

  // Only the page-wide refresh makes the grids forget the pages they have
  // read; a refresh of the grid alone shows the old tags again.
  it.each(["trace", "spans"])(
    "reads the %s list again as soon as the bulk tag dialog is closed",
    async (selectedTab) => {
      harness.selectedTab = selectedTab;
      harness.addTagsProps = null;
      const gridApi = createPagedGridApi(selectedTab);
      if (selectedTab === "trace") harness.traceGridApi = gridApi;
      else harness.spanGridApi = gridApi;
      const refreshed = vi.fn();
      window.addEventListener("observe-refresh", refreshed);

      try {
        renderView();
        await waitFor(() => expect(harness.addTagsProps).not.toBeNull());
        act(() => harness.addTagsProps.onClose());

        expect(refreshed).toHaveBeenCalledTimes(1);
        expect(refreshed.mock.calls[0][0].detail).toEqual({
          observeId: "project-1",
        });
        expect(gridApi.deselectAll).toHaveBeenCalled();

        // A save that ends after the dialog was closed reads it once more.
        act(() => harness.addTagsProps.onSuccess());
        expect(refreshed).toHaveBeenCalledTimes(2);
      } finally {
        window.removeEventListener("observe-refresh", refreshed);
      }
    },
  );
});
