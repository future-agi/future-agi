import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import LLMTracingView from "../LLMTracingView";

// The Voice screen's chart and grid must count one population. The grid reads
// list_voice_calls (voice calls only); the chart reads the trace graph, which
// counts every trace unless it is asked for the voice-call population.

const harness = vi.hoisted(() => ({
  emptyFilters: [],
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
  callLogsGridProps: [],
  llmTracingState: {},
  params: { observeId: "project-1" },
  primaryGraphProps: [],
  traceDetailDrawerProps: [],
  traceGridProps: [],
  toolbarProps: [],
  projectDetail: { source: "observe" },
  removeSimulationCalls: undefined,
  replayState: {
    openReplaySessionDrawer: {},
    setIsReplayDrawerCollapsed: vi.fn(),
    setCreatedReplay: vi.fn(),
    setReplayType: vi.fn(),
    setOpenReplaySessionDrawer: vi.fn(),
  },
  selectedTab: "trace",
  testDetailState: { setTestDetailDrawerOpen: vi.fn() },
  addTagsProps: [],
  snackbar: vi.fn(),
  traceGridSelectedNodes: null,
  traceGridApiExtras: {},
  spanGridSelectedNodes: null,
  spanGridApiExtras: {},
}));

vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => harness.snackbar(...args),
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
  return {
    useUrlState: (key, defaultValue) =>
      ReactModule.useState(
        {
          selectedTab: harness.selectedTab,
          remove_simulation_calls: harness.removeSimulationCalls,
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
    useLLMTracingStoreShallow: (selector) =>
      selector({ ...llmState, ...harness.llmTracingState }),
    useTraceGridStoreShallow: useGrid,
    useSpanGridStoreShallow: useGrid,
  };
});

// Mount the real detail drawer the way TraceGrid does.
vi.mock("../TraceGrid", async () => {
  const ReactModule = await import("react");
  const { default: LLMTracingTraceDetailDrawer } = await import(
    "../LLMTracingTraceDetailDrawer"
  );
  return {
    default: ReactModule.forwardRef((props, ref) => {
      harness.traceGridProps.push(props);
      // Bulk actions read the grid's selection through its ref. Only the
      // trace-grid bulk tests expose it; other tests keep a ref-less grid.
      ReactModule.useImperativeHandle(ref, () =>
        harness.traceGridSelectedNodes
          ? {
              api: {
                getSelectedNodes: () => harness.traceGridSelectedNodes,
                sizeColumnsToFit: () => {},
                ...harness.traceGridApiExtras,
              },
            }
          : null,
      );
      return <LLMTracingTraceDetailDrawer />;
    }),
  };
});

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: (props) => {
    harness.traceDetailDrawerProps.push(props);
    return null;
  },
}));

vi.mock("../SpanGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((_props, ref) => {
      // Only the span bulk-tag test exposes a grid API through the ref.
      ReactModule.useImperativeHandle(ref, () =>
        harness.spanGridSelectedNodes
          ? {
              api: {
                getSelectedNodes: () => harness.spanGridSelectedNodes,
                sizeColumnsToFit: () => {},
                ...harness.spanGridApiExtras,
              },
            }
          : null,
      );
      return null;
    }),
  };
});

vi.mock("src/sections/agents/CallLogs/CallLogsGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((props, _ref) => {
      harness.callLogsGridProps.push(props);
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

vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn(), post: vi.fn() },
  readQuery: vi.fn(),
  endpoints: {
    dashboard: { metrics: "/tracer/dashboard/metrics/" },
    project: {
      addAnnotationValuesForSpan: () => "/annotations/values/",
      getSpanGraphData: () => "/spans/graph/",
      getTrace: (id) => `/traces/${id}/detail/`,
      getTraceGraphData: () => "/traces/graph/",
      spanAttributeKeys: () => "/traces/span-attribute-keys/",
      updateProjectColumnVisibility: () => "/projects/columns/",
    },
  },
}));

vi.mock("../GraphSection/PrimaryGraph", () => ({
  default: (props) => {
    harness.primaryGraphProps.push(props);
    return null;
  },
}));
vi.mock("../GraphSection/AgentGraph", () => ({ default: () => null }));
vi.mock("../GraphSection/AgentPath", () => ({ default: () => null }));
vi.mock("../SelectAllBanner", () => ({ default: () => null }));
vi.mock("src/sections/develop-detail/Common/TotalRowsStatusBar", () => ({
  default: () => null,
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
    harness.addTagsProps.push(props);
    return null;
  },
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

const renderView = (viewProps = {}) => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <React.Suspense fallback={null}>
        <LLMTracingView {...viewProps} />
      </React.Suspense>
    </QueryClientProvider>,
  );
};

const lastPrimaryGraphProps = async () => {
  await waitFor(() =>
    expect(harness.primaryGraphProps.length).toBeGreaterThan(0),
  );
  return harness.primaryGraphProps.at(-1);
};

describe("LLMTracingView graph population", () => {
  beforeEach(() => {
    harness.callLogsGridProps = [];
    harness.primaryGraphProps = [];
    harness.removeSimulationCalls = undefined;
    harness.selectedTab = "trace";
  });

  it("asks the Voice screen's trace graph for voice calls, as its grid lists", async () => {
    harness.projectDetail = { source: "simulator" };
    renderView();

    const props = await lastPrimaryGraphProps();
    expect(props.graphEndpoint).toBe("/traces/graph/");
    expect(props.observeType).toBe("voice");
  });

  it("keeps an observe project's trace graph on every trace", async () => {
    harness.projectDetail = { source: "observe" };
    renderView();

    const props = await lastPrimaryGraphProps();
    expect(props.graphEndpoint).toBe("/traces/graph/");
    expect(props.observeType).toBeUndefined();
  });

  it("never sends the voice scope to the span graph", async () => {
    harness.projectDetail = { source: "simulator" };
    harness.selectedTab = "spans";
    renderView();

    const props = await lastPrimaryGraphProps();
    expect(props.graphEndpoint).toBe("/spans/graph/");
    expect(props.observeType).toBeUndefined();
  });

  it("applies the Voice list's simulation-call toggle to the Voice chart", async () => {
    harness.projectDetail = { source: "simulator" };
    harness.removeSimulationCalls = true;
    renderView();

    const props = await lastPrimaryGraphProps();
    expect(props.observeType).toBe("voice");
    expect(props.removeSimulationCalls).toBe(true);
    // The grid beside it lists calls under the same toggle.
    await waitFor(() =>
      expect(harness.callLogsGridProps.length).toBeGreaterThan(0),
    );
    expect(
      harness.callLogsGridProps.at(-1).params.remove_simulation_calls,
    ).toBe(true);
  });

  it("keeps simulation calls on the Voice chart while the toggle is off", async () => {
    harness.projectDetail = { source: "simulator" };
    renderView();

    const props = await lastPrimaryGraphProps();
    expect(props.observeType).toBe("voice");
    expect(props.removeSimulationCalls).toBe(false);
  });
});

// A voice call's trace id can exist in several projects (a provider account
// shared by several voice projects). Bulk "Add tags" reads each selected
// call's current tags; that read must come from this project's copy.
// GET /tracer/trace/{id}/ returns TraceDetailResult: the tags live under
// `result.trace.tags`.
const traceDetailResponse = (tags) => ({
  data: {
    status: true,
    result: {
      trace: { id: "trace", tags },
      observation_spans: [],
      summary: {},
      graph: {},
    },
  },
});

// A resolved detail response without a readable tag list.
const unreadableDetailResponse = (result) => ({
  data: { status: true, result },
});

// Trace-detail reads, keyed by trace id; other GETs keep the old default.
const DETAIL_URL = /^\/traces\/([^/]+)\/detail\/$/;
const mockTraceDetails = (byId) => {
  axios.get.mockReset();
  axios.get.mockImplementation((url) => {
    const match = DETAIL_URL.exec(url);
    if (!match) return Promise.resolve(traceDetailResponse(["vip"]));
    const response = byId[match[1]] ?? traceDetailResponse([]);
    return response instanceof Error
      ? Promise.reject(response)
      : Promise.resolve(response);
  });
};
const detailReads = () =>
  axios.get.mock.calls.filter(([url]) => DETAIL_URL.test(url));

describe("LLMTracingView voice bulk tags", () => {
  beforeEach(() => {
    harness.callLogsGridProps = [];
    harness.toolbarProps = [];
    harness.addTagsProps = [];
    harness.snackbar.mockReset();
    harness.selectedTab = "trace";
    harness.projectDetail = { source: "simulator" };
    mockTraceDetails({});
  });

  const openBulkTags = async (callIds) => {
    renderView();
    await waitFor(() =>
      expect(harness.callLogsGridProps.some((props) => props.enabled)).toBe(
        true,
      ),
    );

    await act(async () => {
      harness.callLogsGridProps
        .findLast((props) => props.enabled)
        .onSelectionChanged(callIds);
    });
    await act(async () => {
      harness.toolbarProps
        .at(-1)
        .onBulkAction("tags", { currentTarget: document.body });
    });
  };

  it("reads each selected call's current tags from this project's copy", async () => {
    await openBulkTags(["trace-a", "trace-b"]);

    await waitFor(() => expect(detailReads()).toHaveLength(2));
    expect(detailReads().map(([url]) => url)).toEqual([
      "/traces/trace-a/detail/",
      "/traces/trace-b/detail/",
    ]);
    for (const [, config] of detailReads()) {
      expect(config?.params).toEqual({ project_id: "project-1" });
    }
  });

  // The merge base came from `result.tags`, which the detail response does
  // not have, so every call merged into [] and a bulk add would replace the
  // call's existing tags.
  it("merges into each call's stored tags", async () => {
    mockTraceDetails({
      "trace-a": traceDetailResponse(["vip"]),
      "trace-b": traceDetailResponse([{ name: "prod", color: "#3B82F6" }]),
    });

    await openBulkTags(["trace-a", "trace-b"]);

    await waitFor(() => expect(harness.addTagsProps.at(-1)?.open).toBe(true));
    expect(harness.addTagsProps.at(-1).bulkItems).toEqual([
      {
        id: "trace-a",
        type: "trace",
        projectId: "project-1",
        currentTags: ["vip"],
      },
      {
        id: "trace-b",
        type: "trace",
        projectId: "project-1",
        currentTags: [{ name: "prod", color: "#3B82F6" }],
      },
    ]);
  });

  // A read that fails, or succeeds without a readable list, must not become
  // an empty merge base: the bulk write would then replace that call's tags
  // with only the new ones.
  it.each([
    ["a failed request", new Error("network")],
    ["a response without the trace", unreadableDetailResponse({})],
    [
      "a response whose tags are not a list",
      unreadableDetailResponse({ trace: { id: "trace", tags: "prod" } }),
    ],
  ])("does not open the tag popover after %s", async (_label, response) => {
    mockTraceDetails({
      "trace-a": traceDetailResponse(["vip"]),
      "trace-b": response,
    });

    await openBulkTags(["trace-a", "trace-b"]);

    await waitFor(() =>
      expect(harness.snackbar).toHaveBeenCalledWith(
        "Couldn't load the current tags of 1 of 2 selected calls. No tags were changed.",
        { variant: "error" },
      ),
    );
    expect(harness.addTagsProps.some((props) => props.open)).toBe(false);
  });
});

// On the trace grid, bulk "Add tags" merges into each selected trace's tags.
// The list's tags can lag behind a tag write (the bulk PATCH replaces the
// whole list), so the merge base is the writable trace's detail, read from
// the row's project.
describe("LLMTracingView trace grid bulk tags", () => {
  beforeEach(() => {
    harness.toolbarProps = [];
    harness.addTagsProps = [];
    harness.snackbar.mockReset();
    harness.selectedTab = "trace";
    harness.projectDetail = { source: "observe" };
    mockTraceDetails({});
  });

  afterEach(() => {
    harness.traceGridSelectedNodes = null;
    harness.traceGridApiExtras = {};
    harness.spanGridSelectedNodes = null;
    harness.spanGridApiExtras = {};
    harness.selectedTab = "trace";
  });

  // The popover is lazy; its first load in a cold run can take over the
  // default 1 s waitFor timeout.
  const POPOVER_OPEN = { timeout: 5000 };

  // `nodes` are the trace grid's selection; span tests set
  // harness.spanGridSelectedNodes and pass null.
  const openGridBulkTags = async (nodes) => {
    harness.traceGridSelectedNodes = nodes;
    renderView();
    await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));
    // On a cold run the view suspends on its lazy children, and toolbar props
    // captured before that commit belong to a discarded render: their
    // handlers update nothing. The lazy popover rendering means the view has
    // committed, so the latest toolbar props are live.
    await waitFor(
      () => expect(harness.addTagsProps.length).toBeGreaterThan(0),
      POPOVER_OPEN,
    );
    await act(async () => {
      harness.toolbarProps
        .at(-1)
        .onBulkAction("tags", { currentTarget: document.body });
    });
  };

  // After adding `a`, the list can still show the old tags; merging `b` into
  // them would delete `a`.
  it("merges into each trace's stored tags, not the list row's", async () => {
    mockTraceDetails({
      "trace-a": traceDetailResponse(["prod", "a"]),
      "trace-b": traceDetailResponse(["vip"]),
    });
    await openGridBulkTags([
      {
        data: { trace_id: "trace-a", project_id: "project-2", tags: '["prod"]' },
      },
      { data: { trace_id: "trace-b", tags: [] } },
    ]);

    await waitFor(
      () => expect(harness.addTagsProps.at(-1)?.open).toBe(true),
      POPOVER_OPEN,
    );
    expect(harness.addTagsProps.at(-1).bulkItems).toEqual([
      {
        id: "trace-a",
        type: "trace",
        projectId: "project-2",
        currentTags: ["prod", "a"],
      },
      {
        id: "trace-b",
        type: "trace",
        projectId: "project-1",
        currentTags: ["vip"],
      },
    ]);
    // Each read comes from the row's project (this project when unset).
    expect(detailReads().map(([url, config]) => [url, config?.params])).toEqual(
      [
        ["/traces/trace-a/detail/", { project_id: "project-2" }],
        ["/traces/trace-b/detail/", { project_id: "project-1" }],
      ],
    );
  });

  it("does not open the tag popover when a trace's tags cannot be read", async () => {
    mockTraceDetails({
      "trace-a": traceDetailResponse(["prod"]),
      "trace-b": unreadableDetailResponse({}),
    });
    await openGridBulkTags([
      { data: { trace_id: "trace-a", tags: ["prod"] } },
      { data: { trace_id: "trace-b", tags: ["prod"] } },
    ]);

    await waitFor(() =>
      expect(harness.snackbar).toHaveBeenCalledWith(
        "Couldn't load the current tags of 1 of 2 selected rows. No tags were changed.",
        { variant: "error" },
      ),
    );
    expect(harness.addTagsProps.some((props) => props.open)).toBe(false);
  });

  // The grid keeps visited pages for cursor pagination; a bare
  // refreshServerSide() is answered from that memory, so the saved tags never
  // appeared until a manual Reload. The reload must use the grid's own
  // reload, and wait for the popover's saves (onCloseSettled): a read that
  // completes before a save would cache the old rows again.
  it("re-reads the trace list through the grid's reload once the tag popover's saves settle", async () => {
    const reloadList = vi.fn();
    const refreshServerSide = vi.fn();
    const deselectAll = vi.fn();
    harness.traceGridApiExtras = {
      getGridOption: (key) => (key === "context" ? { reloadList } : undefined),
      refreshServerSide,
      deselectAll,
    };
    await openGridBulkTags([{ data: { trace_id: "trace-a", tags: ["prod"] } }]);
    await waitFor(
      () => expect(harness.addTagsProps.at(-1)?.open).toBe(true),
      POPOVER_OPEN,
    );

    const { onCloseSettled } = harness.addTagsProps.at(-1);
    await act(async () => {
      harness.addTagsProps.at(-1).onClose();
    });

    expect(deselectAll).toHaveBeenCalled();
    expect(reloadList).not.toHaveBeenCalled();
    await waitFor(() => expect(harness.addTagsProps.at(-1)?.open).toBe(false));

    // The popover calls the onCloseSettled it had when it was closed.
    await act(async () => {
      onCloseSettled();
    });

    expect(reloadList).toHaveBeenCalledOnce();
    expect(reloadList).toHaveBeenCalledWith(true);
    expect(refreshServerSide).not.toHaveBeenCalled();
  });

  it("re-reads the span list through the grid's reload once the tag popover's saves settle", async () => {
    const reloadList = vi.fn();
    const refreshServerSide = vi.fn();
    const deselectAll = vi.fn();
    harness.selectedTab = "spans";
    harness.spanGridSelectedNodes = [
      { data: { span_id: "span-a", tags: [{ name: "prod", color: "#000" }] } },
    ];
    harness.spanGridApiExtras = {
      getGridOption: (key) => (key === "context" ? { reloadList } : undefined),
      refreshServerSide,
      deselectAll,
    };
    await openGridBulkTags(null);
    await waitFor(
      () => expect(harness.addTagsProps.at(-1)?.open).toBe(true),
      POPOVER_OPEN,
    );
    expect(harness.addTagsProps.at(-1).bulkItems).toEqual([
      expect.objectContaining({ id: "span-a", type: "span" }),
    ]);

    const { onCloseSettled } = harness.addTagsProps.at(-1);
    await act(async () => {
      harness.addTagsProps.at(-1).onClose();
    });
    expect(deselectAll).toHaveBeenCalled();
    expect(reloadList).not.toHaveBeenCalled();

    await act(async () => {
      onCloseSettled();
    });

    expect(reloadList).toHaveBeenCalledOnce();
    expect(reloadList).toHaveBeenCalledWith(true);
    expect(refreshServerSide).not.toHaveBeenCalled();
  });

  // Span-list rows are built without their stored tags. Reading the absent
  // field as [] would make the bulk POST replace each span's tags.
  it("does not open the tag popover for span rows without a tags field", async () => {
    harness.selectedTab = "spans";
    harness.spanGridSelectedNodes = [
      { data: { span_id: "span-a", tags: ["prod"] } },
      { data: { span_id: "span-b" } },
    ];
    await openGridBulkTags(null);

    await waitFor(() =>
      expect(harness.snackbar).toHaveBeenCalledWith(
        "Couldn't load the current tags of 1 of 2 selected rows. No tags were changed.",
        { variant: "error" },
      ),
    );
    expect(harness.addTagsProps.some((props) => props.open)).toBe(false);
  });
});

// /dashboard/users/:userId renders CrossProjectUserDetailPage ->
// <LLMTracingView mode="user">: no observeId in the route, and the trace grid
// is mounted with projectId=null, listing every project's rows. On dev the
// same trace id is one user's row in two projects of one workspace, so the
// detail read must carry the clicked row's project.
describe("LLMTracingView user mode trace detail", () => {
  beforeEach(() => {
    harness.params = { userId: "user-1" };
    harness.projectDetail = { source: "observe" };
    harness.selectedTab = "trace";
    harness.traceDetailDrawerProps = [];
    harness.traceGridProps = [];
    harness.llmTracingState = {
      traceDetailDrawerOpen: {
        traceId: "trace-1",
        projectId: "project-b",
        filters: [],
      },
      setTraceDetailDrawerOpen: vi.fn(),
      visibleTraces: [
        { traceId: "trace-1", projectId: "project-a" },
        { traceId: "trace-1", projectId: "project-b" },
      ],
    };
  });

  afterEach(() => {
    harness.params = { observeId: "project-1" };
    harness.llmTracingState = {};
  });

  it("opens the clicked row's copy, not whichever project is newest", async () => {
    renderView({ mode: "user", userIdForUserMode: "user-1" });

    await waitFor(() =>
      expect(harness.traceDetailDrawerProps.length).toBeGreaterThan(0),
    );
    expect(harness.traceGridProps.at(-1).projectId).toBeNull();
    expect(harness.traceDetailDrawerProps.at(-1)).toMatchObject({
      traceId: "trace-1",
      open: true,
      projectId: "project-b",
    });
  });
});
