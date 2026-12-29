import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import LLMTracingView from "../LLMTracingView";

// Bulk "Add tags" on voice calls: the tags PATCH replaces a call's tags, so
// the popover must start from each call's current tags, which the trace
// detail returns at result.trace.tags.

const harness = vi.hoisted(() => ({
  emptyFilters: [],
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
  addTagsPopoverProps: [],
  callLogsGridProps: [],
  enqueueSnackbar: vi.fn(),
  params: { observeId: "project-1" },
  toolbarProps: [],
  projectDetail: { source: "simulator" },
  replayState: {
    openReplaySessionDrawer: {},
    setIsReplayDrawerCollapsed: vi.fn(),
    setCreatedReplay: vi.fn(),
    setReplayType: vi.fn(),
    setOpenReplaySessionDrawer: vi.fn(),
  },
  testDetailState: { setTestDetailDrawerOpen: vi.fn() },
}));

vi.mock("notistack", async (original) => ({
  ...(await original()),
  enqueueSnackbar: (...args) => harness.enqueueSnackbar(...args),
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
      ReactModule.useState({ selectedTab: "trace" }[key] ?? defaultValue),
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

vi.mock("../TraceGrid", async () => {
  const ReactModule = await import("react");
  return { default: ReactModule.forwardRef((_props, _ref) => null) };
});

vi.mock("src/components/traceDetail/TraceDetailDrawerV2", () => ({
  default: () => null,
}));

vi.mock("../SpanGrid", async () => {
  const ReactModule = await import("react");
  return { default: ReactModule.forwardRef((_props, _ref) => null) };
});

vi.mock("src/sections/topics/explore/TopicFilterBar", () => ({
  default: () => null,
}));

vi.mock("src/sections/agents/CallLogs/CallLogsGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((props, _ref) => {
      // Record committed renders only: a render Suspense discards has
      // handlers bound to a tree that never mounted.
      ReactModule.useEffect(() => {
        harness.callLogsGridProps.push(props);
      });
      return null;
    }),
  };
});

vi.mock("../ObserveToolbar", async () => {
  const ReactModule = await import("react");
  const ObserveToolbarMock = (props) => {
    ReactModule.useEffect(() => {
      harness.toolbarProps.push(props);
    });
    return null;
  };
  return { default: ObserveToolbarMock };
});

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
      getTrace: (id) => `/traces/detail/${id}/`,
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
vi.mock("src/components/traceDetail/AddTagsPopover", async () => {
  const ReactModule = await import("react");
  const AddTagsPopoverMock = (props) => {
    ReactModule.useEffect(() => {
      harness.addTagsPopoverProps.push(props);
    });
    return null;
  };
  return { default: AddTagsPopoverMock };
});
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

const TRACE_TAGS = {
  "call-1": ["keep-me"],
  "call-2": [{ name: "vip", color: "#123456" }],
};

const renderView = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <React.Suspense fallback={null}>
        <LLMTracingView />
      </React.Suspense>
    </QueryClientProvider>,
  );
};

const WAIT = { timeout: 5000 };

const primaryCallGrid = () =>
  harness.callLogsGridProps.filter((props) => props.onSelectionMeta).at(-1);

const traceDetailCalls = () =>
  axios.get.mock.calls.filter(([url]) => url.startsWith("/traces/detail/"));

const selectCallsAndAddTags = async (ids) => {
  renderView();
  await waitFor(() => expect(primaryCallGrid()).toBeTruthy(), WAIT);
  // Re-apply the (idempotent) selection on the latest grid until a committed
  // toolbar render sees it.
  await waitFor(() => {
    act(() => primaryCallGrid().onSelectionChanged(ids));
    expect(harness.toolbarProps.at(-1)?.selectedCount).toBe(ids.length);
  }, WAIT);
  const anchor = document.createElement("button");
  act(() => {
    harness.toolbarProps.at(-1).onBulkAction("tags", { currentTarget: anchor });
  });
  return anchor;
};

describe("LLMTracingView voice bulk Add tags", () => {
  beforeEach(() => {
    harness.addTagsPopoverProps = [];
    harness.callLogsGridProps = [];
    harness.toolbarProps = [];
    harness.enqueueSnackbar.mockReset();
    axios.get.mockReset();
    axios.get.mockImplementation((url) => {
      const match = url.match(/^\/traces\/detail\/(.+)\/$/);
      if (match) {
        return Promise.resolve({
          data: {
            status: true,
            result: {
              trace: { id: match[1], tags: TRACE_TAGS[match[1]] },
              observation_spans: [],
              summary: {},
              graph: {},
            },
          },
        });
      }
      return Promise.resolve({ data: {} });
    });
  });

  it("seeds each selected call with its own current tags from result.trace.tags", async () => {
    const anchor = await selectCallsAndAddTags(["call-1", "call-2"]);

    await waitFor(
      () => expect(harness.addTagsPopoverProps.at(-1).open).toBe(true),
      WAIT,
    );
    const props = harness.addTagsPopoverProps.at(-1);
    expect(props.anchorEl).toBe(anchor);
    expect(props.bulkItems).toEqual([
      { id: "call-1", type: "trace", currentTags: ["keep-me"] },
      {
        id: "call-2",
        type: "trace",
        currentTags: [{ name: "vip", color: "#123456" }],
      },
    ]);
    // Each call's tags are read from this project's copy.
    expect(traceDetailCalls()).toEqual([
      ["/traces/detail/call-1/", { params: { project_id: "project-1" } }],
      ["/traces/detail/call-2/", { params: { project_id: "project-1" } }],
    ]);
  });

  it("does not open the popover with empty tags when a call's read fails", async () => {
    axios.get.mockImplementation((url) =>
      url === "/traces/detail/call-2/"
        ? Promise.reject(new Error("boom"))
        : Promise.resolve({
            data: { result: { trace: { tags: TRACE_TAGS["call-1"] } } },
          }),
    );

    await selectCallsAndAddTags(["call-1", "call-2"]);

    await waitFor(
      () =>
        expect(harness.enqueueSnackbar).toHaveBeenCalledWith(
          "Could not load current tags",
          { variant: "error" },
        ),
      WAIT,
    );
    const props = harness.addTagsPopoverProps.at(-1);
    expect(props.open).toBe(false);
    expect(props.bulkItems).toEqual([]);
  });
});
