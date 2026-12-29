import React from "react";
import { act, render, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { useTopicFilterMeta } from "src/sections/topics/explore/topicFilterStore";
import LLMTracingView from "../LLMTracingView";

const TOPIC_ID = "0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e";

// The Voice screen's chart and grid must count one population. The grid reads
// list_voice_calls (voice calls only); the chart reads the trace graph, which
// counts every trace unless it is asked for the voice-call population.

const harness = vi.hoisted(() => ({
  agentGraphCalls: [],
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
  showCompare: undefined,
  testDetailState: { setTestDetailDrawerOpen: vi.fn() },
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
    default: ReactModule.forwardRef((props, _ref) => {
      harness.traceGridProps.push(props);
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
  return { default: ReactModule.forwardRef((_props, _ref) => null) };
});

// The bar over a list opened from a topic reads the router, which this
// harness does not mount.
vi.mock("src/sections/topics/explore/TopicFilterBar", () => ({
  default: () => null,
}));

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
  useAgentGraph: (...args) => {
    harness.agentGraphCalls.push(args);
    return {
      data: undefined,
      isLoading: false,
      isError: false,
      pollingPaused: false,
    };
  },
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
      getTrace: () => "/traces/detail/",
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

// The Voice list's primary call grid (the compare grid beside it has no
// selection), as last rendered.
const primaryCallGrid = () =>
  harness.callLogsGridProps.filter((props) => props.onSelectionMeta).at(-1);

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

  // "Open all 324 in Trace" on a voice topic: the call list holds the
  // topic's calls, and the server's count of them heads the list.
  it("narrows the Voice list to the topic it was opened from", async () => {
    harness.projectDetail = { source: "simulator" };
    const topic = `want:${TOPIC_ID}`;
    window.history.replaceState({}, "", `/?topic=${topic}`);
    try {
      renderView();
      await waitFor(() => expect(primaryCallGrid()?.params?.topic).toBe(topic));
      // The compare grid lists the same topic's calls.
      expect(harness.callLogsGridProps.at(-1).params.topic).toBe(topic);
      const grid = primaryCallGrid();
      act(() =>
        grid.onPageLoaded({
          count: 324,
          count_is_lower_bound: false,
          results: [],
          metadata: {
            topic_filter: {
              topic_id: TOPIC_ID,
              lens: "want",
              name: "Reschedule",
              matched: 324,
            },
          },
        }),
      );
      expect(useTopicFilterMeta.getState().traces).toMatchObject({
        name: "Reschedule",
        matched: 324,
        listed: 324,
      });
    } finally {
      window.history.replaceState({}, "", "/");
      useTopicFilterMeta.setState({ traces: null });
    }
  });

  it("lists every call when not opened from a topic", async () => {
    harness.projectDetail = { source: "simulator" };
    renderView();

    await waitFor(() => expect(primaryCallGrid()).toBeDefined());
    const grid = primaryCallGrid();
    expect(grid.params).not.toHaveProperty("topic");
    expect(grid.onPageLoaded).toBeUndefined();
  });
});

// The list opened from a topic holds the topic's traces: whatever stands over
// it, the chart, the Agent graph or the Agent path, counts the same ones.
describe("LLMTracingView graphs over a topic's list", () => {
  const topic = `want:${TOPIC_ID}`;

  beforeEach(() => {
    harness.agentGraphCalls = [];
    harness.primaryGraphProps = [];
    harness.selectedTab = "trace";
    harness.showCompare = undefined;
    window.history.replaceState({}, "", `/?topic=${topic}`);
  });

  afterEach(() => {
    harness.showCompare = undefined;
    harness.selectedTab = "trace";
    window.history.replaceState({}, "", "/");
    useTopicFilterMeta.setState({ traces: null });
  });

  it.each(["simulator", "observe"])(
    "draws the chart for the topic of a %s project",
    async (source) => {
      harness.projectDetail = { source };
      renderView();

      expect((await lastPrimaryGraphProps()).topic).toBe(topic);
    },
  );

  it("draws both charts of a comparison for the topic", async () => {
    harness.projectDetail = { source: "observe" };
    harness.showCompare = true;
    renderView();

    const compared = () =>
      harness.primaryGraphProps.findLast((p) => p.graphLabel);
    await waitFor(() => expect(compared()).toBeDefined());
    expect(compared().topic).toBe(topic);
    expect(harness.primaryGraphProps.findLast((p) => !p.graphLabel).topic).toBe(
      topic,
    );
  });

  it("asks the Agent graph and path for the topic", async () => {
    harness.projectDetail = { source: "observe" };
    renderView();

    await lastPrimaryGraphProps();
    // The graph itself, and the path beside it in a comparison.
    expect(
      harness.agentGraphCalls.slice(-2).map(([, , options]) => options.topic),
    ).toEqual([topic, topic]);
  });

  // The Spans list takes no topic, and its graph's request refuses one.
  it("leaves the Spans tab as it is", async () => {
    harness.projectDetail = { source: "observe" };
    harness.selectedTab = "spans";
    renderView();

    const props = await lastPrimaryGraphProps();
    expect(props.graphEndpoint).toBe("/spans/graph/");
    expect(props.topic).toBeUndefined();
    expect(harness.agentGraphCalls.at(-1)[2].topic).toBeUndefined();
  });

  // The Agent graph and path filter at the grain of the grid beside them.
  it("asks the Spans tab's Agent graph and path for the span grain", async () => {
    harness.projectDetail = { source: "observe" };
    harness.selectedTab = "spans";
    renderView();

    await lastPrimaryGraphProps();
    expect(
      harness.agentGraphCalls
        .slice(-2)
        .map(([, , options]) => options.observeType),
    ).toEqual(["span", "span"]);
  });

  it("keeps the Traces tab's Agent graph and path on the trace grain", async () => {
    harness.projectDetail = { source: "observe" };
    renderView();

    await lastPrimaryGraphProps();
    expect(
      harness.agentGraphCalls
        .slice(-2)
        .map(([, , options]) => options.observeType),
    ).toEqual([undefined, undefined]);
  });
});

// In a comparison the Agent graph's second pane filters at the same grain.
describe("LLMTracingView compare Agent graph grain", () => {
  beforeEach(() => {
    harness.agentGraphCalls = [];
    harness.projectDetail = { source: "observe" };
    harness.llmTracingState = { viewMode: "agentGraph" };
    harness.showCompare = true;
    harness.selectedTab = "trace";
  });

  afterEach(() => {
    harness.llmTracingState = {};
    harness.showCompare = undefined;
    harness.selectedTab = "trace";
  });

  // The view's compare Agent Path request (disabled outside Agent Path) and
  // the compare pane's own request share the compare filters; the pane's is
  // the enabled one.
  const comparePaneCalls = () => {
    const comparePath = harness.agentGraphCalls.findLast(
      ([, , options]) => options.enabled === false,
    );
    if (!comparePath) return [];
    return harness.agentGraphCalls.filter(
      ([, filters, options]) =>
        filters === comparePath[1] && options.enabled === true,
    );
  };

  it("asks the Spans tab's compare pane for the span grain", async () => {
    harness.selectedTab = "spans";
    renderView();

    await waitFor(() => expect(comparePaneCalls().length).toBeGreaterThan(0));
    expect(comparePaneCalls().at(-1)[2].observeType).toBe("span");
  });

  it("keeps the Traces tab's compare pane on the trace grain", async () => {
    renderView();

    await waitFor(() => expect(comparePaneCalls().length).toBeGreaterThan(0));
    expect(comparePaneCalls().at(-1)[2].observeType).toBeUndefined();
  });
});

// A voice call's trace id can exist in several projects (a provider account
// shared by several voice projects). Bulk "Add tags" reads each selected
// call's current tags; that read must come from this project's copy.
describe("LLMTracingView voice bulk tags", () => {
  beforeEach(() => {
    harness.callLogsGridProps = [];
    harness.toolbarProps = [];
    harness.selectedTab = "trace";
    harness.projectDetail = { source: "simulator" };
    axios.get.mockReset();
    axios.get.mockResolvedValue({ data: { result: { tags: ["vip"] } } });
  });

  it("reads each selected call's current tags from this project's copy", async () => {
    renderView();
    await waitFor(() =>
      expect(harness.callLogsGridProps.some((props) => props.enabled)).toBe(
        true,
      ),
    );

    await act(async () => {
      harness.callLogsGridProps
        .findLast((props) => props.enabled)
        .onSelectionChanged(["trace-a", "trace-b"]);
    });
    await act(async () => {
      harness.toolbarProps
        .at(-1)
        .onBulkAction("tags", { currentTarget: document.body });
    });

    await waitFor(() => expect(axios.get).toHaveBeenCalledTimes(2));
    for (const [url, config] of axios.get.mock.calls) {
      expect(url).toBe("/traces/detail/");
      expect(config?.params).toEqual({ project_id: "project-1" });
    }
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
