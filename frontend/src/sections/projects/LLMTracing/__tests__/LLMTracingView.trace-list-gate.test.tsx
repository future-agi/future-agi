import React from "react";
import { flushSync } from "react-dom";
import { act, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import LLMTracingView from "../LLMTracingView";
import { savedViewStorageKeys } from "../savedViewStorage";
import loadCallLogsGrid from "../loadCallLogsGrid";

// The trace list waits for the project's source because simulator projects
// list voice calls instead. A source this browser read for the project before
// lets the list start alongside the project detail read. These tests pin that
// the list request inputs are the same either way, for every source.

type Props = Record<string, any>;

const harness = vi.hoisted(() => ({
  emptyFilters: [] as unknown[],
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
  params: { observeId: "project-1" } as Record<string, string>,
  projectDetail: undefined as { source?: string } | undefined,
  // react-query v5: a failed read drops placeholder data; placeholder data
  // (the previous project's) reports isSuccess with isPlaceholderData.
  projectDetailError: false,
  projectDetailPlaceholder: false,
  traceGridProps: [] as Record<string, any>[],
  spanGridProps: [] as Record<string, any>[],
  callLogsGridProps: [] as Record<string, any>[],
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
  useAuthContext: () => ({ role: "Admin", user: { id: "user-1" } }),
}));

vi.mock("react-helmet-async", () => ({ Helmet: () => null }));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
  useNavigate: () => vi.fn(),
  useParams: () => harness.params,
}));

vi.mock("src/routes/hooks/use-url-state", async () => {
  const ReactModule = await import("react");
  return {
    useUrlState: (key: string, defaultValue: unknown) =>
      ReactModule.useState(key === "selectedTab" ? "trace" : defaultValue),
  };
});

vi.mock("src/sections/project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => harness.observeHeader,
}));

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({
    data: harness.projectDetail,
    isPlaceholderData: harness.projectDetailPlaceholder,
    isSuccess:
      harness.projectDetail !== undefined && !harness.projectDetailError,
    isError: harness.projectDetailError,
  }),
}));

vi.mock("../useLLMTracingFilters", async () => {
  const ReactModule = await import("react");
  return {
    useLLMTracingFilters: (
      defaultFilters: unknown,
      defaultDateFilter: unknown,
    ) => {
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
  const useGrid = (selector: (state: typeof gridState) => unknown) =>
    selector(
      ReactModule.useSyncExternalStore(subscribe, getSnapshot, getSnapshot),
    );
  return {
    resetSpanGridStore: vi.fn(),
    resetTraceGridStore: vi.fn(),
    useLLMTracingStoreShallow: (selector: (state: Props) => unknown) =>
      selector(llmState),
    useTraceGridStoreShallow: useGrid,
    useSpanGridStoreShallow: useGrid,
  };
});

vi.mock("../TraceGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((props: Props, _ref) => {
      harness.traceGridProps.push(props);
      return <div data-testid={`trace-grid-${props.compareType}`} />;
    }),
  };
});

vi.mock("../SpanGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((props: Props, _ref) => {
      harness.spanGridProps.push(props);
      return null;
    }),
  };
});

vi.mock("src/sections/agents/CallLogs/CallLogsGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((props: Props, _ref) => {
      harness.callLogsGridProps.push(props);
      return null;
    }),
  };
});

// Counts every load of the voice grid chunk, per test: a module factory runs
// only once per file, so it cannot.
vi.mock("../loadCallLogsGrid", () => ({
  default: vi.fn(() => import("src/sections/agents/CallLogs/CallLogsGrid")),
}));

vi.mock("../ObserveToolbar", () => ({ default: () => null }));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAnnotationQueuesList: () => ({ data: { results: [] }, isLoading: false }),
  useAddQueueItems: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/sections/annotations/queues/create-queue-drawer", () => ({
  default: () => null,
}));

vi.mock("src/sections/test-detail/states", () => ({
  useTestDetailSideDrawerStoreShallow: (selector: (state: Props) => unknown) =>
    selector(harness.testDetailState),
}));

vi.mock("src/sections/projects/UsersView/useProjectFilterField", () => ({
  default: () => null,
}));

vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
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
  useReplaySessionsStoreShallow: (selector: (state: Props) => unknown) =>
    selector(harness.replayState),
  useSessionsGridStore: { getState: () => ({ setToggledNodes: vi.fn() }) },
}));

vi.mock("src/api/project/replay-sessions", () => ({
  useCreateReplaySessions: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal<Record<string, unknown>>()),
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
vi.mock("../SelectAllBanner", () => ({ default: () => null }));
vi.mock("../FilterChips", () => ({ default: () => null }));
vi.mock("../TracingControls", () => ({ default: () => null }));
vi.mock("../CustomColumnDialog", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("src/components/tooltip", () => ({
  default: ({ children }: { children: React.ReactNode }) => children,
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

const STORAGE_KEY = "observe-project-source-v1";
// Only known sources are remembered; any other confirmed non-simulator
// source still lists traces, after project detail.
const REMEMBERED_SOURCES = ["observe", "prototype", "demo"];
const NON_SIMULATOR_SOURCES = [...REMEMBERED_SOURCES, "future-direct-write"];

let queryClient: QueryClient;
// A new element on every call, so a rerender re-reads the mocked project detail.
const view = (viewProps: Props = {}) => (
  <QueryClientProvider client={queryClient}>
    <React.Suspense fallback={null}>
      <LLMTracingView {...viewProps} />
    </React.Suspense>
  </QueryClientProvider>
);

const lastPrimaryTraceGrid = () =>
  harness.traceGridProps
    .filter((props) => props.compareType === "primary")
    .at(-1);

// Everything the primary trace grid turns into its list request.
const requestInputs = (props: Props | undefined) =>
  JSON.parse(
    JSON.stringify({
      enabled: props?.enabled,
      projectId: props?.projectId,
      filters: props?.filters,
      extraFilters: props?.extraFilters,
      metricFilters: props?.metricFilters,
      hasEvalFilter: props?.hasEvalFilter,
      runtimeLatencySort: props?.runtimeLatencySort,
      showErrors: props?.showErrors,
      columns: props?.columns,
    }),
  );

const remember = (sources: Record<string, string>) =>
  window.localStorage.setItem(STORAGE_KEY, JSON.stringify(sources));

const resetHarness = () => {
  window.localStorage.clear();
  harness.params = { observeId: "project-1" };
  harness.projectDetail = undefined;
  harness.projectDetailError = false;
  harness.projectDetailPlaceholder = false;
  harness.traceGridProps = [];
  harness.spanGridProps = [];
  harness.callLogsGridProps = [];
  vi.mocked(loadCallLogsGrid).mockClear();
  queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
};

const lastGridProps = (props: Props[], compareType: string) =>
  props.filter((gridProps) => gridProps.compareType === compareType).at(-1);

const lastListGrids = () => [
  lastGridProps(harness.traceGridProps, "primary"),
  lastGridProps(harness.traceGridProps, "compare"),
  lastGridProps(harness.spanGridProps, "primary"),
  lastGridProps(harness.spanGridProps, "compare"),
];

const traceListBox = () =>
  window.getComputedStyle(
    screen.getByTestId("trace-grid-primary").parentElement!,
  );

describe("LLMTracingView voice grid preload", () => {
  beforeEach(resetHarness);

  it("does not load the voice grid code for a remembered trace project", async () => {
    remember({ "project-1": "observe" });
    render(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
    expect(loadCallLogsGrid).not.toHaveBeenCalled();
  });

  it("loads the voice grid code before project detail for a remembered simulator project", async () => {
    // Project detail never resolves in this test.
    remember({ "project-1": "simulator" });
    render(view());
    await waitFor(() => expect(loadCallLogsGrid).toHaveBeenCalled());
    // Loaded only: nothing mounts until project detail confirms the source.
    expect(harness.callLogsGridProps).toHaveLength(0);
  });
});

describe("LLMTracingView trace list gate", () => {
  beforeEach(resetHarness);

  it.each(REMEMBERED_SOURCES)(
    "starts the %s list before project detail with the same request inputs",
    async (source) => {
      remember({ "project-1": source });
      const { rerender } = render(view());
      await waitFor(() => expect(lastPrimaryTraceGrid()).toBeDefined());
      const early = requestInputs(lastPrimaryTraceGrid());
      expect(early.enabled).toBe(true);

      harness.projectDetail = { source };
      rerender(view());
      await waitFor(() =>
        expect(requestInputs(lastPrimaryTraceGrid())).toEqual(early),
      );
      // A project detail read always refreshes the remembered source.
      expect(
        JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}"),
      ).toEqual({ "project-1": source });
    },
  );

  it.each(NON_SIMULATOR_SOURCES)(
    "sends the same %s list request inputs with or without a remembered source",
    async (source) => {
      harness.projectDetail = { source };
      const first = render(view());
      await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));
      const withoutHint = requestInputs(lastPrimaryTraceGrid());
      first.unmount();

      harness.traceGridProps = [];
      remember({ "project-1": source });
      render(view());
      await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));
      expect(requestInputs(lastPrimaryTraceGrid())).toEqual(withoutHint);
    },
  );

  it("shows the early trace list only once project detail confirms the source", async () => {
    remember({ "project-1": "observe" });
    const { rerender } = render(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));
    expect(screen.getByTestId("trace-grid-primary")).not.toBeVisible();
    // Laid out but invisible: a grid inside display: none requests no rows.
    const box = screen.getByTestId("trace-grid-primary").parentElement!;
    expect(window.getComputedStyle(box).display).toBe("block");
    expect(window.getComputedStyle(box).visibility).toBe("hidden");

    harness.projectDetail = { source: "observe" };
    rerender(view());
    await waitFor(() =>
      expect(screen.getByTestId("trace-grid-primary")).toBeVisible(),
    );
    expect(lastPrimaryTraceGrid()?.enabled).toBe(true);
  });

  it("waits for project detail when nothing is remembered for the project", async () => {
    remember({ "project-2": "observe" });
    const { rerender } = render(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()).toBeDefined());
    expect(harness.traceGridProps.some((props) => props.enabled)).toBe(false);
    expect(harness.spanGridProps.some((props) => props.enabled)).toBe(false);

    harness.projectDetail = { source: "observe" };
    rerender(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));
    expect(
      JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}"),
    ).toMatchObject({ "project-1": "observe", "project-2": "observe" });
  });

  it("never starts the trace list for a remembered simulator project", async () => {
    remember({ "project-1": "simulator" });
    const { rerender } = render(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()).toBeDefined());
    expect(harness.traceGridProps.some((props) => props.enabled)).toBe(false);
    // The voice-call grids mount from the resolved source only.
    expect(harness.callLogsGridProps).toHaveLength(0);

    harness.projectDetail = { source: "simulator" };
    rerender(view());
    await waitFor(() =>
      expect(harness.callLogsGridProps.some((props) => props.enabled)).toBe(
        true,
      ),
    );
    expect(harness.traceGridProps.some((props) => props.enabled)).toBe(false);
  });

  it("lets project detail overrule a remembered source that changed", async () => {
    remember({ "project-1": "observe" });
    const { rerender } = render(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));
    // The list may start from the remembered source, but stays hidden.
    expect(screen.getByTestId("trace-grid-primary")).not.toBeVisible();

    harness.projectDetail = { source: "simulator" };
    rerender(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(false));
    await waitFor(() =>
      expect(harness.callLogsGridProps.some((props) => props.enabled)).toBe(
        true,
      ),
    );
    expect(screen.getByTestId("trace-grid-primary")).not.toBeVisible();
    expect(
      window.getComputedStyle(
        screen.getByTestId("trace-grid-primary").parentElement!,
      ).display,
    ).toBe("none");
    expect(
      JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}"),
    ).toEqual({ "project-1": "simulator" });
  });

  it("does not mount the voice-call grids for other projects", async () => {
    harness.projectDetail = { source: "observe" };
    render(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));
    expect(harness.callLogsGridProps).toHaveLength(0);
  });

  it("keeps user mode on its org-scoped list without remembered sources", async () => {
    harness.params = { userId: "user-1" };
    remember({ "user-1": "simulator" });
    render(view({ mode: "user", userIdForUserMode: "user-1" }));
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));
    expect(lastPrimaryTraceGrid()?.projectId).toBeNull();
    expect(lastPrimaryTraceGrid()?.sourceConfirmed).toBe(true);
    expect(
      JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}"),
    ).toEqual({ "user-1": "simulator" });
  });

  it("holds all four list grids until project detail confirms the source", async () => {
    remember({ "project-1": "observe" });
    const { rerender } = render(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));
    expect(lastListGrids().map((props) => props?.sourceConfirmed)).toEqual([
      false,
      false,
      false,
      false,
    ]);

    harness.projectDetail = { source: "observe" };
    rerender(view());
    await waitFor(() =>
      expect(lastListGrids().map((props) => props?.sourceConfirmed)).toEqual([
        true,
        true,
        true,
        true,
      ]),
    );
  });

  it("waits for project detail when the remembered source is unknown", async () => {
    remember({ "project-1": "future-direct-write" });
    const { rerender } = render(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()).toBeDefined());
    expect(harness.traceGridProps.some((props) => props.enabled)).toBe(false);

    harness.projectDetail = { source: "future-direct-write" };
    rerender(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));
    expect(lastPrimaryTraceGrid()?.sourceConfirmed).toBe(true);
  });

  it("stops a hinted list when project detail fails", async () => {
    remember({ "project-1": "observe" });
    const { rerender } = render(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));

    harness.projectDetailError = true;
    rerender(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(false));
    expect(lastPrimaryTraceGrid()?.sourceConfirmed).toBe(false);
    expect(lastListGrids().some((props) => props?.enabled)).toBe(false);
  });

  it("stops a hinted list when project detail has no source", async () => {
    remember({ "project-1": "observe" });
    const { rerender } = render(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));

    harness.projectDetail = {};
    rerender(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(false));
    expect(lastPrimaryTraceGrid()?.sourceConfirmed).toBe(false);
  });

  it("never confirms from the previous project's placeholder detail", async () => {
    harness.projectDetail = { source: "observe" };
    harness.projectDetailPlaceholder = true;
    const { rerender } = render(view());
    // With nothing remembered, the placeholder may start a hidden request.
    await waitFor(() => expect(lastPrimaryTraceGrid()?.enabled).toBe(true));
    expect(lastPrimaryTraceGrid()?.sourceConfirmed).toBe(false);
    expect(traceListBox().visibility).toBe("hidden");

    harness.projectDetailPlaceholder = false;
    rerender(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.sourceConfirmed).toBe(true),
    );
    expect(traceListBox().visibility).toBe("visible");
  });

  it("keeps the voice grids off on the previous project's simulator placeholder", async () => {
    harness.projectDetail = { source: "simulator" };
    harness.projectDetailPlaceholder = true;
    const { rerender } = render(view());
    await waitFor(() =>
      expect(harness.callLogsGridProps.length).toBeGreaterThan(0),
    );
    expect(harness.callLogsGridProps.some((props) => props.enabled)).toBe(
      false,
    );

    harness.projectDetailPlaceholder = false;
    rerender(view());
    await waitFor(() =>
      expect(harness.callLogsGridProps.some((props) => props.enabled)).toBe(
        true,
      ),
    );
  });

  it("keeps the early request's saved extra filters when project detail confirms the source", async () => {
    remember({ "project-1": "observe" });
    window.localStorage.setItem(
      savedViewStorageKeys("user-1", "workspace-1", "project-1").filters,
      JSON.stringify({
        tabType: "trace",
        extra_filters: [
          {
            column_id: "customer.tier",
            property_id: "custom_attribute:customer.tier",
            filter_config: {
              col_type: "SPAN_ATTRIBUTE",
              filter_type: "text",
              filter_op: "equals",
              filter_value: "gold",
            },
          },
        ],
      }),
    );
    const { rerender } = render(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.extraFilters).toHaveLength(1),
    );
    const early = requestInputs(lastPrimaryTraceGrid());
    expect(early.enabled).toBe(true);

    // Restoring again would give the rows new ids, a new request key, and
    // abort the early request.
    harness.projectDetail = { source: "observe" };
    rerender(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.sourceConfirmed).toBe(true),
    );
    expect(requestInputs(lastPrimaryTraceGrid())).toEqual(early);
  });

  it("lets a remembered simulator source win over placeholder detail", async () => {
    remember({ "project-1": "simulator" });
    harness.projectDetail = { source: "observe" };
    harness.projectDetailPlaceholder = true;
    render(view());
    await waitFor(() => expect(lastPrimaryTraceGrid()).toBeDefined());
    expect(harness.traceGridProps.some((props) => props.enabled)).toBe(false);
    expect(harness.spanGridProps.some((props) => props.enabled)).toBe(false);
  });
});

// An in-place switch from project A to project B: the route param changes, and
// react-query keeps A's detail as placeholder data (isPlaceholderData) until
// B's own detail arrives. Nothing of A's may be remembered for B or confirm B.
describe("LLMTracingView in-place project switch", () => {
  beforeEach(resetHarness);

  const storedSources = () =>
    JSON.parse(window.localStorage.getItem(STORAGE_KEY) || "{}");

  // Props rendered after the switch only, so A's renders cannot satisfy or
  // break an assertion.
  const mountMarks = () => ({
    trace: harness.traceGridProps.length,
    span: harness.spanGridProps.length,
    voice: harness.callLogsGridProps.length,
  });
  const afterMark = (props: Props[], from: number) => props.slice(from);

  it("remembers nothing for B from A's placeholder detail and holds B unconfirmed", async () => {
    // A is a confirmed observe project.
    harness.projectDetail = { source: "observe" };
    const { rerender } = render(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.sourceConfirmed).toBe(true),
    );
    expect(storedSources()).toEqual({ "project-1": "observe" });

    // Switch to B (nothing remembered): B's detail is still A's, as placeholder.
    const mark = mountMarks();
    harness.params = { observeId: "project-2" };
    harness.projectDetailPlaceholder = true;
    rerender(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.projectId).toBe("project-2"),
    );

    // Guard: the remember effect skips placeholder data. Without
    // `projectDetailIsPlaceholder` it would write "project-2": "observe" here.
    expect(storedSources()).toEqual({ "project-1": "observe" });
    // Guard: resolveTraceListSources ignores the placeholder for
    // confirmedSource. Without it all four grids would report confirmed.
    expect(lastListGrids().map((props) => props?.sourceConfirmed)).toEqual([
      false,
      false,
      false,
      false,
    ]);
    expect(
      afterMark(harness.traceGridProps, mark.trace).some(
        (props) => props.sourceConfirmed,
      ),
    ).toBe(false);
    expect(
      afterMark(harness.spanGridProps, mark.span).some(
        (props) => props.sourceConfirmed,
      ),
    ).toBe(false);
    // A hidden early request may start from the placeholder when nothing is
    // remembered (resolveTraceListSources), but only ever as B's request.
    expect(
      afterMark(harness.traceGridProps, mark.trace).every(
        (props) => props.projectId === "project-2",
      ),
    ).toBe(true);
    expect(traceListBox().visibility).toBe("hidden");

    // B's own detail resolves: only now is it confirmed and remembered.
    harness.projectDetailPlaceholder = false;
    rerender(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.sourceConfirmed).toBe(true),
    );
    expect(storedSources()).toEqual({
      "project-1": "observe",
      "project-2": "observe",
    });
  });

  it("starts no trace list for B from A's simulator placeholder", async () => {
    harness.projectDetail = { source: "simulator" };
    const { rerender } = render(view());
    await waitFor(() =>
      expect(harness.callLogsGridProps.some((props) => props.enabled)).toBe(
        true,
      ),
    );
    expect(harness.traceGridProps.some((props) => props.enabled)).toBe(false);

    const mark = mountMarks();
    harness.params = { observeId: "project-2" };
    harness.projectDetailPlaceholder = true;
    rerender(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.projectId).toBe("project-2"),
    );
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    // Guard: requestSource never turns A's simulator placeholder into B's
    // trace list, and the voice grids do not run on it either.
    expect(
      afterMark(harness.traceGridProps, mark.trace).some(
        (props) => props.enabled,
      ),
    ).toBe(false);
    expect(
      afterMark(harness.spanGridProps, mark.span).some(
        (props) => props.enabled,
      ),
    ).toBe(false);
    expect(
      afterMark(harness.callLogsGridProps, mark.voice).some(
        (props) => props.enabled,
      ),
    ).toBe(false);
    expect(storedSources()).toEqual({ "project-1": "simulator" });

    // B turns out to be an observe project: its own detail starts the list.
    harness.projectDetail = { source: "observe" };
    harness.projectDetailPlaceholder = false;
    rerender(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.sourceConfirmed).toBe(true),
    );
    expect(lastPrimaryTraceGrid()?.enabled).toBe(true);
    expect(storedSources()).toEqual({
      "project-1": "simulator",
      "project-2": "observe",
    });
  });

  it("keeps B's remembered simulator source over A's placeholder, then uses the voice path once B confirms", async () => {
    remember({ "project-2": "simulator" });
    harness.projectDetail = { source: "observe" };
    const { rerender } = render(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.sourceConfirmed).toBe(true),
    );
    expect(storedSources()).toEqual({
      "project-2": "simulator",
      "project-1": "observe",
    });

    const mark = mountMarks();
    harness.params = { observeId: "project-2" };
    harness.projectDetailPlaceholder = true;
    rerender(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.projectId).toBe("project-2"),
    );
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });

    // Guard: the remember effect skips placeholder data. Without
    // `projectDetailIsPlaceholder` it would overwrite B's remembered
    // "simulator" with A's "observe" here.
    expect(storedSources()).toEqual({
      "project-2": "simulator",
      "project-1": "observe",
    });
    // Guard: the remembered source wins over the placeholder for requests, so
    // B's trace and span lists never start, and nothing is confirmed.
    expect(
      afterMark(harness.traceGridProps, mark.trace).some(
        (props) => props.enabled,
      ),
    ).toBe(false);
    expect(
      afterMark(harness.spanGridProps, mark.span).some(
        (props) => props.enabled,
      ),
    ).toBe(false);
    expect(lastListGrids().map((props) => props?.sourceConfirmed)).toEqual([
      false,
      false,
      false,
      false,
    ]);
    // The voice grids do not run on A's observe placeholder.
    expect(
      afterMark(harness.callLogsGridProps, mark.voice).some(
        (props) => props.enabled,
      ),
    ).toBe(false);

    // B's own detail confirms simulator: the voice path runs.
    harness.projectDetail = { source: "simulator" };
    harness.projectDetailPlaceholder = false;
    rerender(view());
    await waitFor(() =>
      expect(
        afterMark(harness.callLogsGridProps, mark.voice).some(
          (props) => props.enabled,
        ),
      ).toBe(true),
    );
    expect(
      afterMark(harness.traceGridProps, mark.trace).some(
        (props) => props.enabled,
      ),
    ).toBe(false);
    expect(lastListGrids().map((props) => props?.sourceConfirmed)).toEqual([
      false,
      false,
      false,
      false,
    ]);
    expect(storedSources()).toEqual({
      "project-1": "observe",
      "project-2": "simulator",
    });
  });

  const makeTierFilter = (value: string) => ({
    column_id: "customer.tier",
    property_id: "custom_attribute:customer.tier",
    filter_config: {
      col_type: "SPAN_ATTRIBUTE",
      filter_type: "text",
      filter_op: "equals",
      filter_value: value,
    },
  });

  const seedStoredFilters = (
    projectId: string,
    payload: Record<string, unknown>,
  ) => {
    window.localStorage.setItem(
      savedViewStorageKeys("user-1", "workspace-1", projectId).filters!,
      JSON.stringify(payload),
    );
  };

  it("drops A's chip filters when switching to B with none stored", async () => {
    remember({ "project-1": "observe", "project-2": "observe" });
    seedStoredFilters("project-1", {
      tabType: "trace",
      extra_filters: [makeTierFilter("gold")],
    });
    const { rerender } = render(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.extraFilters).toHaveLength(1),
    );

    const headerReset =
      harness.observeHeader.setHeaderConfig.mock.calls.at(-1)?.[0]
        ?.resetFilters;
    act(() => {
      flushSync(() => {
        headerReset?.();
      });
    });
    harness.params = { observeId: "project-2" };
    rerender(view());

    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.projectId).toBe("project-2"),
    );
    const p2Primary = harness.traceGridProps.filter(
      (props) =>
        props.projectId === "project-2" && props.compareType === "primary",
    );
    expect(p2Primary.length).toBeGreaterThan(0);
    expect(p2Primary.every((props) => props.extraFilters.length === 0)).toBe(
      true,
    );
  });

  it("uses B's own stored filters after switching from A", async () => {
    remember({ "project-1": "observe", "project-2": "observe" });
    seedStoredFilters("project-1", {
      tabType: "trace",
      extra_filters: [makeTierFilter("gold")],
    });
    seedStoredFilters("project-2", {
      tabType: "trace",
      extra_filters: [makeTierFilter("silver")],
    });
    const { rerender } = render(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.extraFilters).toHaveLength(1),
    );

    const headerReset =
      harness.observeHeader.setHeaderConfig.mock.calls.at(-1)?.[0]
        ?.resetFilters;
    act(() => {
      flushSync(() => {
        headerReset?.();
      });
    });
    harness.params = { observeId: "project-2" };
    rerender(view());

    await waitFor(() => {
      const filters = lastPrimaryTraceGrid()?.extraFilters ?? [];
      expect(filters).toHaveLength(1);
      expect(filters[0]?.filter_config?.filter_value).toBe("silver");
    });
  });

  it("drops A's compare filters when switching to B", async () => {
    remember({ "project-1": "observe", "project-2": "observe" });
    seedStoredFilters("project-1", {
      tabType: "trace",
      showCompare: true,
      extra_filters: [],
      compare_extra_filters: [makeTierFilter("gold")],
    });
    window.localStorage.setItem(
      savedViewStorageKeys("user-1", "workspace-1", "project-1").display!,
      JSON.stringify({ showCompare: true }),
    );
    const { rerender } = render(view());
    await waitFor(() =>
      expect(
        lastGridProps(harness.traceGridProps, "compare")?.extraFilters,
      ).toHaveLength(1),
    );

    const headerReset =
      harness.observeHeader.setHeaderConfig.mock.calls.at(-1)?.[0]
        ?.resetFilters;
    act(() => {
      flushSync(() => {
        headerReset?.();
      });
    });
    harness.params = { observeId: "project-2" };
    rerender(view());

    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.projectId).toBe("project-2"),
    );
    const p2Compare = harness.traceGridProps.filter(
      (props) =>
        props.projectId === "project-2" && props.compareType === "compare",
    );
    expect(p2Compare.every((props) => props.extraFilters.length === 0)).toBe(
      true,
    );
  });

  it("drops chips on Back/Forward project switch without calling resetFilters", async () => {
    remember({ "project-1": "observe", "project-2": "observe" });
    harness.params = { observeId: "project-2" };
    seedStoredFilters("project-2", {
      tabType: "trace",
      extra_filters: [makeTierFilter("gold")],
    });
    const { rerender } = render(view());
    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.extraFilters).toHaveLength(1),
    );

    harness.params = { observeId: "project-1" };
    rerender(view());

    await waitFor(() =>
      expect(lastPrimaryTraceGrid()?.projectId).toBe("project-1"),
    );
    const p1Primary = harness.traceGridProps.filter(
      (props) =>
        props.projectId === "project-1" && props.compareType === "primary",
    );
    expect(p1Primary.length).toBeGreaterThan(0);
    expect(p1Primary.every((props) => props.extraFilters.length === 0)).toBe(
      true,
    );
  });
});
