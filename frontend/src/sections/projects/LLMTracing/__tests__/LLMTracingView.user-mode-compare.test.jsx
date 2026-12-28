import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { enqueueSnackbar } from "notistack";
import axios from "src/utils/axios";
import LLMTracingView from "../LLMTracingView";
import { OBSERVE_LIST_REFRESH_EVENT } from "../../observeEvents";
import { getTraceGridRowId } from "../traceGridRowId";

const harness = vi.hoisted(() => ({
  emptyFilters: [],
  navigate: vi.fn(),
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
  llmTracingState: {},
  params: { userId: "user-1" },
  selectedTraceRowIds: [],
  traceSelectAll: false,
  addDatasetProps: [],
  urlParams: new Map(),
  urlListeners: new Set(),
  toolbarProps: [],
  navigate: vi.fn(),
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
  useNavigate: () => harness.navigate,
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
  let cachedSelectAll = false;
  let cachedSnapshot = {
    toggledNodes: [],
    selectAll: false,
    totalRowCount: 0,
    totalRowCountLowerBound: 0,
    totalRowCountIsLowerBound: false,
  };
  const getTraceSnapshot = () => {
    if (
      cachedRowIds !== harness.selectedTraceRowIds ||
      cachedSelectAll !== harness.traceSelectAll
    ) {
      cachedRowIds = harness.selectedTraceRowIds;
      cachedSelectAll = harness.traceSelectAll;
      cachedSnapshot = {
        toggledNodes: harness.selectedTraceRowIds,
        selectAll: harness.traceSelectAll,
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
  return { default: ReactModule.forwardRef((_props, _ref) => null) };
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
  default: (props) => {
    harness.addDatasetProps.push(props);
    return null;
  },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/traceDetailDrawer/AnnotateDrawer", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown",
  () => ({ default: () => null }),
);

const buildEnvelope = ({
  id,
  project,
  name,
  input,
  output,
  durationMs,
  totalTokens,
  totalCost,
  tags,
}) => ({
  data: {
    status: true,
    result: {
      trace: { id, project, name, input, output, error: false, tags },
      observation_spans: [
        {
          observation_span: {
            id: `${project}-root`,
            project,
            trace: id,
            parent_span_id: null,
            name: `${name} span`,
            observation_type: "llm",
            start_time: "2026-04-01T12:00:00Z",
            latency_ms: durationMs,
            total_tokens: totalTokens,
            cost: totalCost,
            model: "gpt-4o",
            status: "OK",
            tags,
          },
          children: [],
        },
      ],
      summary: {
        total_spans: 1,
        total_duration_ms: durationMs,
        total_tokens: totalTokens,
        total_prompt_tokens: Math.floor(totalTokens / 2),
        total_completion_tokens: Math.ceil(totalTokens / 2),
        total_cost: totalCost,
        error_count: 0,
        span_type_counts: { llm: 1 },
      },
      graph: { nodes: [], edges: [] },
    },
  },
});

describe("LLMTracingView user-mode cross-project comparison", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    harness.params = { userId: "user-1" };
    harness.urlParams.clear();
    harness.toolbarProps = [];
    harness.traceSelectAll = false;
    harness.addDatasetProps = [];
    harness.selectedTraceRowIds = [
      getTraceGridRowId(
        { project_id: "proj-alpha", trace_id: "trace-shared" },
        { crossProject: true },
      ),
      getTraceGridRowId(
        { project_id: "proj-beta", trace_id: "trace-shared" },
        { crossProject: true },
      ),
    ];
    axios.get.mockImplementation((url, config) => {
      const pid = config?.params?.project_id;
      if (pid === "proj-alpha") {
        return Promise.resolve(
          buildEnvelope({
            id: "trace-shared",
            project: "proj-alpha",
            name: "Alpha Project Trace",
            input: "Prompt Alpha",
            output: "Answer Alpha",
            durationMs: 250,
            totalTokens: 400,
            totalCost: 0.004,
            tags: ["alpha-tag"],
          }),
        );
      }
      if (pid === "proj-beta") {
        return Promise.resolve(
          buildEnvelope({
            id: "trace-shared",
            project: "proj-beta",
            name: "Beta Project Trace",
            input: "Prompt Beta",
            output: "Answer Beta",
            durationMs: 600,
            totalTokens: 900,
            totalCost: 0.009,
            tags: ["beta-tag"],
          }),
        );
      }
      return Promise.reject(
        new Error(`Unexpected unpinned project_id: ${pid}`),
      );
    });
  });

  afterEach(() => {
    harness.selectedTraceRowIds = [];
    harness.traceSelectAll = false;
  });

  const renderUserMode = () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={createTheme()}>
          <React.Suspense fallback={null}>
            <LLMTracingView mode="user" userIdForUserMode="user-1" />
          </React.Suspense>
        </ThemeProvider>
      </QueryClientProvider>,
    );
  };

  it("refuses Move to dataset for a header select-all on the user page", async () => {
    harness.traceSelectAll = true;
    harness.selectedTraceRowIds = [];
    renderUserMode();

    await waitFor(() => {
      expect(harness.toolbarProps.length).toBeGreaterThan(0);
      expect(harness.addDatasetProps.length).toBeGreaterThan(0);
    });
    act(() => {
      harness.toolbarProps.at(-1).onBulkAction("dataset");
    });

    expect(enqueueSnackbar).toHaveBeenCalledWith(
      "Select-all across projects can't be added to a dataset. Pick specific items.",
      { variant: "info" },
    );
    expect(harness.addDatasetProps.at(-1).actionToDataset).toBe(false);
  });

  it("opens Move to dataset for picked rows on the user page", async () => {
    renderUserMode();

    await waitFor(() => {
      expect(harness.toolbarProps.length).toBeGreaterThan(0);
      expect(harness.addDatasetProps.length).toBeGreaterThan(0);
    });
    act(() => {
      harness.toolbarProps.at(-1).onBulkAction("dataset");
    });

    expect(enqueueSnackbar).not.toHaveBeenCalledWith(
      "Select-all across projects can't be added to a dataset. Pick specific items.",
      expect.anything(),
    );
    await waitFor(() =>
      expect(harness.addDatasetProps.at(-1).actionToDataset).toBe(true),
    );
    expect(harness.addDatasetProps.at(-1).selectAll).toBe(false);
  });

  it("preserves distinct (project_id, trace_id) pairs when comparing same trace_id across projects with observeId === null", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });

    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={createTheme()}>
          <React.Suspense fallback={null}>
            <LLMTracingView mode="user" userIdForUserMode="user-1" />
          </React.Suspense>
        </ThemeProvider>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));

    expect(harness.toolbarProps.at(-1).selectedCount).toBe(2);
    act(() => {
      harness.toolbarProps.at(-1).onBulkAction("compare");
    });

    expect(harness.urlParams.get("compareTraces")).toBe(
      "proj-alpha:trace-shared,proj-beta:trace-shared",
    );
    await waitFor(() => {
      expect(screen.getByText("Alpha Project Trace")).toBeInTheDocument();
      expect(screen.getByText("Beta Project Trace")).toBeInTheDocument();
    });

    expect(axios.get).toHaveBeenCalledWith(
      "/tracer/trace/trace-shared/",
      expect.objectContaining({ params: { project_id: "proj-alpha" } }),
    );
    expect(axios.get).toHaveBeenCalledWith(
      "/tracer/trace/trace-shared/",
      expect.objectContaining({ params: { project_id: "proj-beta" } }),
    );

    const colA = screen.getByTestId("trace-compare-column-trace-a");
    const colB = screen.getByTestId("trace-compare-column-trace-b");
    expect(within(colA).getByText("Alpha Project Trace")).toBeInTheDocument();
    expect(within(colA).getByText("Project: proj-alpha")).toBeInTheDocument();
    expect(within(colB).getByText("Beta Project Trace")).toBeInTheDocument();
    expect(within(colB).getByText("Project: proj-beta")).toBeInTheDocument();

    fireEvent.click(screen.getByTestId("trace-compare-swap"));

    await waitFor(() => {
      expect(
        within(screen.getByTestId("trace-compare-column-trace-a")).getByText(
          "Beta Project Trace",
        ),
      ).toBeInTheDocument();
      expect(
        within(screen.getByTestId("trace-compare-column-trace-b")).getByText(
          "Alpha Project Trace",
        ),
      ).toBeInTheDocument();
    });
  });

  describe("Add evaluators", () => {
    const storedDrafts = new Map();
    const testStorage = {
      clear: () => storedDrafts.clear(),
      getItem: (key) => storedDrafts.get(key) ?? null,
      setItem: (key, value) => storedDrafts.set(key, String(value)),
    };
    const renderUserMode = () =>
      render(
        <QueryClientProvider
          client={
            new QueryClient({ defaultOptions: { queries: { retry: false } } })
          }
        >
          <ThemeProvider theme={createTheme()}>
            <React.Suspense fallback={null}>
              <LLMTracingView mode="user" userIdForUserMode="user-1" />
            </React.Suspense>
          </ThemeProvider>
        </QueryClientProvider>,
      );
    const applyExtraFilters = async (filters) => {
      await waitFor(() =>
        expect(harness.toolbarProps.length).toBeGreaterThan(0),
      );
      act(() => {
        harness.toolbarProps.at(-1).onApplyExtraFilters(filters);
      });
    };
    const openAddEvals = async () => {
      await waitFor(() =>
        expect(harness.toolbarProps.length).toBeGreaterThan(0),
      );
      act(() => {
        harness.toolbarProps.at(-1).onAddEvals();
      });
      const url = harness.navigate.mock.calls.at(-1)[0];
      const params = new URLSearchParams(url.split("?")[1]);
      const draft = JSON.parse(
        testStorage.getItem(`task-draft-${params.get("draft")}`),
      );
      return { url, params, values: draft.values };
    };
    const projectRow = (op, value) => ({
      column_id: "project_id",
      filter_config: {
        col_type: "SYSTEM_METRIC",
        filter_type: "text",
        filter_op: op,
        filter_value: value,
      },
    });

    beforeEach(() => {
      harness.selectedTraceRowIds = [];
      testStorage.clear();
      vi.stubGlobal("localStorage", testStorage);
    });
    afterEach(() => vi.unstubAllGlobals());

    it("scopes the draft to the user and never writes project=null", async () => {
      renderUserMode();
      const { url, params, values } = await openAddEvals();

      expect(url).not.toContain("null");
      expect(params.has("project")).toBe(false);
      expect(values.project).toBe("");
      expect(values.filters).toEqual([
        expect.objectContaining({
          propertyId: "user_id",
          fieldCategory: "system",
          filterConfig: expect.objectContaining({
            filterOp: "equals",
            filterValue: "user-1",
          }),
        }),
      ]);
    });

    it("fills the project from a single Project filter and drops that row", async () => {
      renderUserMode();
      await applyExtraFilters([projectRow("equals", "proj-alpha")]);
      const { params, values } = await openAddEvals();

      expect(params.get("project")).toBe("proj-alpha");
      expect(values.project).toBe("proj-alpha");
      expect(values.filters.map((f) => f.propertyId)).toEqual(["user_id"]);
    });

    it("keeps a negative Project filter and leaves the project empty", async () => {
      renderUserMode();
      await applyExtraFilters([projectRow("not_equals", "proj-alpha")]);
      const { params, values } = await openAddEvals();

      expect(params.has("project")).toBe(false);
      expect(values.project).toBe("");
      expect(values.filters.map((f) => f.propertyId)).toEqual([
        "user_id",
        "project_id",
      ]);
      expect(values.filters[1].filterConfig.filterOp).toBe("not_equals");
    });
  });

  it("ignores passive observe-list-refresh events on simulator voice projects (OBS-E2E-008) while preserving explicit auto-refresh", async () => {
    harness.params = { observeId: "voice-proj-1" };
    harness.projectDetail = { source: "simulator" };
    harness.callLogsAutoRefresh.mockClear();

    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <QueryClientProvider client={queryClient}>
        <ThemeProvider theme={createTheme()}>
          <LLMTracingView mode="project" />
        </ThemeProvider>
      </QueryClientProvider>,
    );

    await waitFor(() => {
      act(() => {
        window.dispatchEvent(
          new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
            detail: {
              observeId: "voice-proj-1",
              passive: true,
              target: "trace",
              reason: "interval",
            },
          }),
        );
        window.dispatchEvent(
          new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
            detail: {
              observeId: "voice-proj-1",
              passive: true,
              target: "trace",
              reason: "focus",
            },
          }),
        );
      });
      expect(harness.callLogsAutoRefresh).not.toHaveBeenCalled();
    });

    // Explicit non-passive auto-refresh (when user turns polling on) still works.
    await waitFor(() => {
      act(() => {
        window.dispatchEvent(
          new CustomEvent(OBSERVE_LIST_REFRESH_EVENT, {
            detail: { observeId: "voice-proj-1" },
          }),
        );
      });
      expect(harness.callLogsAutoRefresh).toHaveBeenCalledTimes(1);
    });
  });

  it("omits onSaveAsNewView in user mode and passes a handler in project mode", async () => {
    const userClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    harness.params = { userId: "user-1" };
    harness.toolbarProps = [];

    const userView = render(
      <QueryClientProvider client={userClient}>
        <ThemeProvider theme={createTheme()}>
          <LLMTracingView mode="user" />
        </ThemeProvider>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));
    expect(
      harness.toolbarProps[harness.toolbarProps.length - 1].onSaveAsNewView,
    ).toBeUndefined();
    userView.unmount();

    const projectClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    harness.params = { observeId: "proj-1" };
    harness.toolbarProps = [];

    const projectView = render(
      <QueryClientProvider client={projectClient}>
        <ThemeProvider theme={createTheme()}>
          <LLMTracingView mode="project" />
        </ThemeProvider>
      </QueryClientProvider>,
    );

    await waitFor(() => expect(harness.toolbarProps.length).toBeGreaterThan(0));
    expect(
      typeof harness.toolbarProps[harness.toolbarProps.length - 1]
        .onSaveAsNewView,
    ).toBe("function");
    projectView.unmount();
  });

  it("keeps date window query params when switching Group-by to Sessions in user mode", async () => {
    const sessionWindow = JSON.stringify({
      dateFilter: ["2026-11-02 00:00:00", "2026-11-09 23:59:59"],
      dateOption: "7D",
    });
    const traceWindow = JSON.stringify({
      dateFilter: ["2026-11-01 00:00:00", "2026-11-08 23:59:59"],
      dateOption: "7D",
    });
    const spanWindow = JSON.stringify({
      dateFilter: ["2026-10-20 00:00:00", "2026-10-27 23:59:59"],
      dateOption: "Custom",
    });
    const current = new URLSearchParams({
      userTab: "traces",
      selectedTab: "spans",
      sessionDateFilter: sessionWindow,
      primaryTraceDateFilter: traceWindow,
      primarySpanDateFilter: spanWindow,
    });
    window.history.replaceState({}, "", `/dashboard/users/user-1?${current}`);
    harness.navigate.mockReset();

    try {
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      render(
        <QueryClientProvider client={queryClient}>
          <ThemeProvider theme={createTheme()}>
            <LLMTracingView mode="user" userIdForUserMode="user-1" />
          </ThemeProvider>
        </QueryClientProvider>,
      );

      await waitFor(() =>
        expect(harness.toolbarProps.length).toBeGreaterThan(0),
      );
      act(() => {
        harness.toolbarProps.at(-1).onGroupByChange("sessions");
      });

      expect(harness.navigate).toHaveBeenCalledTimes(1);
      const dest = harness.navigate.mock.calls[0][0];
      expect(dest.pathname).toBe("/dashboard/users/user-1");
      const next = new URLSearchParams(dest.search);
      expect(next.get("userTab")).toBe("sessions");
      expect(next.get("sessionDateFilter")).toBe(sessionWindow);
      expect(next.get("primaryTraceDateFilter")).toBe(traceWindow);
      expect(next.get("primarySpanDateFilter")).toBe(spanWindow);
    } finally {
      window.history.replaceState({}, "", "/");
    }
  });
});
