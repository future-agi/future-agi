// The toolbar search is one reserved "input_output" leaf in the graph's own
// extraFilters, so the list, chips, saved views and Clear all carry it.
import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import LLMTracingView from "../LLMTracingView";

const harness = vi.hoisted(() => ({
  emptyFilters: [],
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
  llmTracingState: {},
  params: { userId: "user-1" },
  selectedTraceRowIds: [],
  urlParams: new Map(),
  urlListeners: new Set(),
  toolbarProps: [],
  traceGrids: {},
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
  callLogsAutoRefresh: vi.fn(),
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Admin" }),
}));

vi.mock("react-helmet-async", () => ({ Helmet: () => null }));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => vi.fn(),
  useParams: () => harness.params,
}));

vi.mock("src/routes/hooks/use-url-state", async () => {
  const ReactModule = await import("react");
  const subscribe = (listener) => {
    harness.urlListeners.add(listener);
    return () => harness.urlListeners.delete(listener);
  };
  const emit = () => {
    harness.urlListeners.forEach((l) => l());
  };
  return {
    useUrlState: (key, defaultValue) => {
      const defaultRef = ReactModule.useRef(defaultValue);
      const getVal = () =>
        harness.urlParams.has(key)
          ? harness.urlParams.get(key)
          : { selectedTab: harness.selectedTab }[key] ?? defaultRef.current;
      const value = ReactModule.useSyncExternalStore(subscribe, getVal, getVal);
      const setValue = ReactModule.useCallback(
        (next) => {
          const prev = getVal();
          const resolved = typeof next === "function" ? next(prev) : next;
          harness.urlParams.set(key, resolved);
          emit();
        },
        [key],
      );
      const removeValue = ReactModule.useCallback(() => {
        harness.urlParams.delete(key);
        emit();
      }, [key]);
      return [value, setValue, removeValue];
    },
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
  let cachedRowIds = null;
  let cachedSnapshot = {
    toggledNodes: [],
    selectAll: false,
    totalRowCount: 0,
    totalRowCountLowerBound: 0,
    totalRowCountIsLowerBound: false,
  };
  const getTraceSnapshot = () => {
    if (cachedRowIds !== harness.selectedTraceRowIds) {
      cachedRowIds = harness.selectedTraceRowIds;
      cachedSnapshot = {
        toggledNodes: harness.selectedTraceRowIds,
        selectAll: false,
        totalRowCount: harness.selectedTraceRowIds.length,
        totalRowCountLowerBound: harness.selectedTraceRowIds.length,
        totalRowCountIsLowerBound: false,
      };
    }
    return cachedSnapshot;
  };
  const useTraceGrid = (selector) =>
    selector(
      ReactModule.useSyncExternalStore(
        subscribe,
        getTraceSnapshot,
        getTraceSnapshot,
      ),
    );
  const emptyGrid = {
    toggledNodes: [],
    selectAll: false,
    totalRowCount: 0,
    totalRowCountLowerBound: 0,
    totalRowCountIsLowerBound: false,
  };
  const useSpanGrid = (selector) =>
    selector(
      ReactModule.useSyncExternalStore(
        subscribe,
        () => emptyGrid,
        () => emptyGrid,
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

const STABLE_INVENTORY = { attributes: [], inventoryControlProps: {} };
vi.mock("../useCursorAttributeInventory", () => ({
  useCursorAttributeInventory: () => STABLE_INVENTORY,
}));

vi.mock("../TraceGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((props, _ref) => {
      harness.traceGrids[props.compareType] = props;
      return null;
    }),
  };
});

vi.mock("../SpanGrid", async () => {
  const ReactModule = await import("react");
  return { default: ReactModule.forwardRef((_props, _ref) => null) };
});

vi.mock("src/sections/agents/CallLogs/CallLogsGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((_props, ref) => {
      ReactModule.useImperativeHandle(ref, () => ({
        autoRefresh: harness.callLogsAutoRefresh,
      }));
      return null;
    }),
  };
});

vi.mock("../ObserveToolbar", () => ({
  default: (props) => {
    harness.toolbarProps.push(props);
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

vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid={`icon-${icon}`} />,
}));

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  readQuery: vi.fn(),
  endpoints: {
    dashboard: { metrics: "/tracer/dashboard/metrics/" },
    project: {
      addAnnotationValuesForSpan: () => "/annotations/values/",
      getSpanGraphData: () => "/spans/graph/",
      getTrace: (id) => `/tracer/trace/${id}/`,
      getTraceGraphData: () => "/traces/graph/",
      spanAttributeKeys: () => "/traces/span-attribute-keys/",
      updateProjectColumnVisibility: () => "/projects/columns/",
    },
  },
}));

vi.mock("../GraphSection/PrimaryGraph", () => ({ default: () => null }));
vi.mock("../GraphSection/AgentGraph", () => ({ default: () => null }));
vi.mock("../GraphSection/AgentPath", () => ({ default: () => null }));
vi.mock("../SelectAllBanner", () => ({ default: () => null }));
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

const searchLeaves = (filters) =>
  (filters || []).filter((filter) => filter.column_id === "input_output");

const mountView = async () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={createTheme()}>
        <React.Suspense fallback={null}>
          <LLMTracingView mode="project" />
        </React.Suspense>
      </ThemeProvider>
    </QueryClientProvider>,
  );
  await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));
  // A first render a lazy child suspends is discarded: wait for an effect,
  // which only a committed render runs, before acting on the toolbar.
  await waitFor(() =>
    expect(harness.observeHeader.registerGetViewConfig).toHaveBeenCalled(),
  );
};

const toolbar = () => harness.toolbarProps.at(-1);

// Act once the trace list is ready, then change the search exactly once.
const search = async (value, graph = "primary") => {
  await waitFor(() => expect(harness.traceGrids[graph]?.enabled).toBe(true));
  act(() => toolbar().onInputOutputSearchChange(value));
  await waitFor(() => expect(toolbar().inputOutputSearch).toBe(value));
};

describe("LLMTracingView input/output search", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    harness.params = { observeId: "proj-search" };
    harness.projectDetail = { source: "observe" };
    harness.urlParams.clear();
    harness.toolbarProps = [];
    harness.traceGrids = {};
    harness.selectedTraceRowIds = [];
    harness.observeHeader.activeViewConfig = null;
    window.localStorage.clear();
  });

  it("wires the toolbar search into the primary trace list filters", async () => {
    await mountView();
    expect(toolbar().onInputOutputSearchChange).toEqual(expect.any(Function));
    expect(toolbar().inputOutputSearch).toBe("");
    expect(toolbar().inputOutputSearchTarget).toBe("primary");

    await search("Needle_%");
    expect(searchLeaves(harness.traceGrids.primary.extraFilters)).toEqual([
      expect.objectContaining({
        column_id: "input_output",
        filter_config: {
          col_type: "SYSTEM_METRIC",
          filter_type: "text",
          filter_op: "contains",
          filter_value: "Needle_%",
        },
      }),
    ]);
    expect(searchLeaves(harness.traceGrids.compare?.extraFilters)).toEqual([]);

    // A new term replaces the leaf; it never adds a second one.
    await search("other");
    expect(searchLeaves(harness.traceGrids.primary.extraFilters)).toHaveLength(
      1,
    );

    await search("");
    expect(searchLeaves(harness.traceGrids.primary.extraFilters)).toEqual([]);
  });

  it("keeps ordinary filters when the search changes", async () => {
    await mountView();
    const model = {
      column_id: "model",
      filter_config: {
        col_type: "SYSTEM_METRIC",
        filter_type: "text",
        filter_op: "equals",
        filter_value: "model-a",
      },
    };
    await waitFor(() => expect(harness.traceGrids.primary?.enabled).toBe(true));
    act(() => toolbar().onApplyExtraFilters([model]));
    await waitFor(() =>
      expect(harness.traceGrids.primary.extraFilters).toEqual([model]),
    );

    await search("needle");
    expect(harness.traceGrids.primary.extraFilters).toEqual([
      model,
      expect.objectContaining({ column_id: "input_output" }),
    ]);

    await search("");
    expect(harness.traceGrids.primary.extraFilters).toEqual([model]);
  });

  it("saves the search with the view's filters", async () => {
    await mountView();
    await search("Saved Text");
    await waitFor(() => {
      const getConfig = harness.observeHeader.registerGetViewConfig.mock.calls
        .map(([fn]) => fn)
        .filter((fn) => typeof fn === "function")
        .at(-1);
      expect(searchLeaves(getConfig().extra_filters)).toEqual([
        expect.objectContaining({
          filter_config: expect.objectContaining({
            filter_value: "Saved Text",
          }),
        }),
      ]);
    });
  });

  it("restores the search from a saved view's filters", async () => {
    harness.observeHeader.activeViewConfig = {
      display: {},
      filters: [],
      extra_filters: [
        {
          column_id: "input_output",
          display_name: "Input or output",
          filter_config: {
            col_type: "SYSTEM_METRIC",
            filter_type: "text",
            filter_op: "contains",
            filter_value: "From View",
          },
        },
      ],
    };
    await mountView();
    await waitFor(() => expect(toolbar().inputOutputSearch).toBe("From View"));
    expect(searchLeaves(harness.traceGrids.primary.extraFilters)).toHaveLength(
      1,
    );
  });

  it("edits the comparison graph's filters while its pane is selected", async () => {
    harness.urlParams.set("showCompare", true);
    harness.urlParams.set("selectedGraph", "compare");
    await mountView();
    expect(toolbar().inputOutputSearchTarget).toBe("compare");

    await search("compare text", "compare");
    expect(searchLeaves(harness.traceGrids.compare.extraFilters)).toEqual([
      expect.objectContaining({
        filter_config: expect.objectContaining({
          filter_value: "compare text",
        }),
      }),
    ]);
    expect(searchLeaves(harness.traceGrids.primary.extraFilters)).toEqual([]);
  });
});
