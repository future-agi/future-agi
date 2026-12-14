import React from "react";
import { act, render } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { OBSERVE_LINK_FILTER_PARAM } from "../common";
import LLMTracingView from "../LLMTracingView";

const harness = vi.hoisted(() => ({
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
  // Every render of the primary trace list, in order. The list's request is
  // built from these props, so the first one is what its first request sends.
  primaryTraceGridRenders: [],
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
      ReactModule.useState(key === "selectedTab" ? "trace" : defaultValue),
  };
});

// Link hydration does not depend on the Skills flag; keeping it off keeps the
// skill chip-label probe, source bar and cohort strip (and their requests) out
// of this harness, so only the trace list's inputs are under test.
vi.mock(
  "src/sections/skills/runtime/skillTracesFlag",
  async (importOriginal) => ({
    ...(await importOriginal()),
    useSkillTracesEnabled: () => false,
  }),
);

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

// TraceGrid builds its list request (and its datasource identity) from
// `extraFilters` and `enabled`; record both on every primary render.
vi.mock("../TraceGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef((props, _ref) => {
      if (props.compareType === "primary") {
        harness.primaryTraceGridRenders.push({
          enabled: props.enabled,
          extraFilters: JSON.stringify(props.extraFilters ?? null),
        });
      }
      return null;
    }),
  };
});

vi.mock("../SpanGrid", async () => {
  const ReactModule = await import("react");
  return { default: ReactModule.forwardRef((_props, _ref) => null) };
});

vi.mock("../ObserveToolbar", () => ({ default: () => null }));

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

const VERSION_ID = "0b6f2c1e-4a5d-4c3b-9e8f-1a2b3c4d5e6f";

// The shape a skill surface links with: one exact version item.
const versionItem = (filterOp = "equals") => ({
  column_id: "skill.version_id",
  group: 0,
  filter_config: {
    col_type: "SKILL",
    filter_type: "text",
    filter_op: filterOp,
    filter_value: VERSION_ID,
  },
});

const setSearch = (search) => {
  window.history.replaceState({}, "", search ? `/?${search}` : "/");
};

const linkSearch = (items, tab = "traces") =>
  `tab=${tab}&${OBSERVE_LINK_FILTER_PARAM}=${encodeURIComponent(
    JSON.stringify(items),
  )}`;

async function renderView() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  await act(async () => {
    render(
      <QueryClientProvider client={queryClient}>
        <React.Suspense fallback={<div>Loading tracing view</div>}>
          <LLMTracingView />
        </React.Suspense>
      </QueryClientProvider>,
    );
  });
}

const renders = () => harness.primaryTraceGridRenders;
const parsedFilters = (entry) => JSON.parse(entry.extraFilters) || [];

describe("LLMTracingView trace list first request with a link scope", () => {
  beforeEach(() => {
    window.localStorage.clear();
    harness.primaryTraceGridRenders.length = 0;
    setSearch("");
  });

  it("hands the trace list the link's SKILL filter from its first render", async () => {
    setSearch(linkSearch([versionItem()]));
    await renderView();

    expect(renders().length).toBeGreaterThan(0);
    // The list may only request once it is enabled; it must be enabled at
    // some point, or this test proves nothing about its request.
    expect(renders().some((entry) => entry.enabled)).toBe(true);
    const [first] = renders();
    expect(parsedFilters(first)).toEqual([
      expect.objectContaining({
        column_id: "skill.version_id",
        filter_config: expect.objectContaining({
          col_type: "SKILL",
          filter_op: "equals",
          filter_value: VERSION_ID,
        }),
      }),
    ]);
    // No render (enabled or not) ever carried a different scope: an unfiltered
    // render first, or rows re-hydrated with new ids, would each give the list
    // a different request key and replace its datasource.
    const distinct = new Set(renders().map((entry) => entry.extraFilters));
    expect([...distinct]).toEqual([first.extraFilters]);
  });

  it("leaves the trace list unscoped when the link's SKILL item can't be read", async () => {
    // The server has no `contains` for a version id, so the item is unreadable.
    setSearch(linkSearch([versionItem("contains")]));
    await renderView();

    expect(renders().length).toBeGreaterThan(0);
    expect(renders().every((entry) => parsedFilters(entry).length === 0)).toBe(
      true,
    );
  });

  it("seeds no link rows on the first request when a saved view-<id> tab is active", async () => {
    // A readable item: without the saved-view check it would scope the list,
    // so an unscoped list here comes from the saved-view tab alone.
    setSearch(linkSearch([versionItem()], "view-saved-1"));
    await renderView();

    expect(renders().length).toBeGreaterThan(0);
    expect(renders().some((entry) => entry.enabled)).toBe(true);
    expect(parsedFilters(renders()[0])).toEqual([]);
    expect(renders().every((entry) => parsedFilters(entry).length === 0)).toBe(
      true,
    );
  });

  it("keeps the unscoped first request when the page is opened without a link", async () => {
    setSearch("tab=traces");
    await renderView();

    expect(renders().length).toBeGreaterThan(0);
    expect(renders().some((entry) => entry.enabled)).toBe(true);
    expect(renders().every((entry) => parsedFilters(entry).length === 0)).toBe(
      true,
    );
  });
});
