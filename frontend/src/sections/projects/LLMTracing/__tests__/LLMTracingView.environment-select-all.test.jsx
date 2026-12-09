import React from "react";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import LLMTracingView from "../LLMTracingView";
import {
  ALL_ENVIRONMENTS,
  ENVIRONMENT_COLUMN_ID,
  environmentFilter,
  useObserveEnvironmentStore,
} from "../../observeEnvironment";

// With an environment picked in the Observe header, the "select all
// matching" bulk actions must act on the same rows the grid lists: the
// queue selection filter and the Add-data select-all source both carry the
// environment filter. The view narrows its filters once (observeEnvironment.js),
// so the grids, graphs, export and these payloads read one source.
const harness = vi.hoisted(() => {
  const createStore = (initialState) => {
    let state = initialState;
    const listeners = new Set();
    return {
      getSnapshot: () => state,
      subscribe: (listener) => {
        listeners.add(listener);
        return () => listeners.delete(listener);
      },
      set: (nextState) => {
        state = { ...state, ...nextState };
        listeners.forEach((listener) => listener());
      },
      reset: () => {
        state = initialState;
        listeners.forEach((listener) => listener());
      },
    };
  };

  return {
    addItems: vi.fn(),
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
    selectedGraph: "primary",
    selectedTab: "trace",
    traceStore: createStore({
      toggledNodes: [],
      selectAll: false,
      totalRowCount: 7,
      totalRowCountLowerBound: 7,
      totalRowCountIsLowerBound: false,
    }),
    spanStore: createStore({
      toggledNodes: [],
      selectAll: false,
      totalRowCount: 5,
      totalRowCountLowerBound: 5,
      totalRowCountIsLowerBound: false,
    }),
    validatedFilters: {},
    addDataOpts: null,
    spanExcludedPhysicalId: JSON.stringify([
      "project-1",
      "trace-2",
      "span-excluded",
      "2026-08-25T10:00:00.000000Z",
    ]),
  };
});

const mixedCatalogFilters = [
  {
    column_id: "quality_eval",
    property_id: "eval:quality-eval",
    filter_config: {
      filter_type: "number",
      filter_op: "greater_than",
      filter_value: 0.8,
      col_type: "EVAL_METRIC",
    },
  },
  {
    column_id: "quality_label",
    property_id: "annotation:quality-label",
    filter_config: {
      filter_type: "categorical",
      filter_op: "in",
      filter_value: ["approved"],
      col_type: "ANNOTATION",
    },
  },
  {
    column_id: "customer.tier",
    property_id: "custom_attribute:customer.tier",
    filter_config: {
      filter_type: "text",
      filter_op: "equals",
      filter_value: "enterprise",
      col_type: "SPAN_ATTRIBUTE",
    },
  },
];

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
        key === "selectedTab"
          ? harness.selectedTab
          : key === "selectedGraph"
            ? harness.selectedGraph
            : defaultValue,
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
    useLLMTracingFilters: (defaultFilters, defaultDateFilter, filterKey) => {
      const [filters, setFilters] = ReactModule.useState(defaultFilters);
      const [dateFilter, setDateFilter] =
        ReactModule.useState(defaultDateFilter);
      return {
        filters,
        setFilters,
        validatedFilters:
          harness.validatedFilters[filterKey] || harness.emptyFilters,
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
  return {
    resetSpanGridStore: vi.fn(),
    resetTraceGridStore: vi.fn(),
    useLLMTracingStoreShallow: (selector) => selector(llmState),
    useTraceGridStoreShallow: (selector) =>
      selector(
        ReactModule.useSyncExternalStore(
          harness.traceStore.subscribe,
          harness.traceStore.getSnapshot,
          harness.traceStore.getSnapshot,
        ),
      ),
    useSpanGridStoreShallow: (selector) =>
      selector(
        ReactModule.useSyncExternalStore(
          harness.spanStore.subscribe,
          harness.spanStore.getSnapshot,
          harness.spanStore.getSnapshot,
        ),
      ),
  };
});

vi.mock("../TraceGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef(({ compareType, enabled }, _ref) => (
      <div
        data-testid={`${compareType}-trace-grid`}
        data-enabled={String(enabled)}
      >
        <button
          type="button"
          onClick={() =>
            harness.traceStore.set({
              selectAll: true,
              toggledNodes: ["trace-excluded"],
            })
          }
        >
          Header select all traces
        </button>
      </div>
    )),
  };
});

vi.mock("../SpanGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef(({ compareType, enabled }, _ref) => (
      <div
        data-testid={`${compareType}-span-grid`}
        data-enabled={String(enabled)}
      >
        <button
          type="button"
          onClick={() =>
            harness.spanStore.set({
              selectAll: true,
              toggledNodes: [harness.spanExcludedPhysicalId],
            })
          }
        >
          Header select all spans
        </button>
      </div>
    )),
  };
});

vi.mock("../ObserveToolbar", () => ({
  default: (props) => (
    <div>
      <output
        data-testid="observe-toolbar-filter-state"
        data-catalog-filter-count={props.graphFilters?.length || 0}
        data-has-eval-filter={String(props.hasEvalFilter)}
        data-show-errors={String(props.showErrors)}
        data-show-non-annotated={String(props.showNonAnnotated)}
      />
      <button
        type="button"
        onClick={() => props.onApplyExtraFilters(mixedCatalogFilters)}
      >
        Apply mixed catalog filters
      </button>
      <button type="button" onClick={props.onToggleEvalFilter}>
        Toggle eval-only
      </button>
      <button type="button" onClick={props.onToggleErrors}>
        Toggle errors
      </button>
      <button type="button" onClick={props.onToggleNonAnnotated}>
        Toggle non-annotated
      </button>
      <button
        type="button"
        onClick={(event) => props.onBulkAction("annotation-queue", event)}
      >
        Add selected rows to annotation queue
      </button>
    </div>
  ),
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAnnotationQueuesList: () => ({
    data: {
      results: [
        {
          id: "manager-queue",
          name: "Manager Queue",
          status: "active",
          viewer_role: "manager",
          viewer_roles: ["manager"],
        },
      ],
    },
    isLoading: false,
  }),
  useAddQueueItems: () => ({ mutate: harness.addItems, isPending: false }),
}));

vi.mock("src/sections/annotations/queues/create-queue-drawer", () => ({
  default: () => null,
}));

vi.mock("src/sections/test-detail/states", () => ({
  resetState: vi.fn(),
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

vi.mock("src/api/project/saved-views", () => ({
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
vi.mock("src/sections/common/AddData/addDataStore", () => ({
  openAddData: (opts) => {
    harness.addDataOpts = opts;
  },
}));
vi.mock("src/components/traceDetailDrawer/AnnotateDrawer", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/project-detail/ColumnDropdown/ColumnConfigureDropDown",
  () => ({ default: () => null }),
);

const traceSystemFilter = {
  column_id: "status",
  filter_config: {
    filter_type: "text",
    filter_op: "equals",
    filter_value: "OK",
    col_type: "SYSTEM_METRIC",
  },
};

const spanSystemFilter = {
  column_id: "span_name",
  filter_config: {
    filter_type: "text",
    filter_op: "contains",
    filter_value: "tool",
    col_type: "SYSTEM_METRIC",
  },
};

async function confirmQueueSelection(user) {
  await user.click(await screen.findByText("Manager Queue"));
  // Observe deliberately requires confirmation and caps each add at 1,000.
  // The source IDs, filters, and exclusions must retain their existing contract.
  expect(harness.addItems).not.toHaveBeenCalled();
  expect(
    await screen.findByRole("dialog", {
      name: /Add .* items to Manager Queue/,
    }),
  ).toBeInTheDocument();
  await user.click(screen.getByRole("button", { name: "Confirm add" }));
}

async function renderView(viewProps = {}) {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  let rendered;
  await act(async () => {
    rendered = render(
      <QueryClientProvider client={queryClient}>
        <React.Suspense fallback={<div>Loading tracing view</div>}>
          <LLMTracingView {...viewProps} />
        </React.Suspense>
      </QueryClientProvider>,
    );
  });
  return rendered;
}

const STAGING = environmentFilter("staging");
const environmentFilters = (filters) =>
  (filters || []).filter(
    (filter) => filter?.column_id === ENVIRONMENT_COLUMN_ID,
  );

const lastQueueSelection = () =>
  harness.addItems.mock.calls.at(-1)?.[0]?.selection;

async function addAllMatchingToQueue(user, selectAllLabel) {
  await user.click(await screen.findByRole("button", { name: selectAllLabel }));
  await user.click(screen.getByRole("button", { name: /add selected rows/i }));
  await confirmQueueSelection(user);
  await waitFor(() => expect(harness.addItems).toHaveBeenCalled());
}

describe("LLMTracingView select-all actions under an environment pick", () => {
  beforeEach(() => {
    window.localStorage?.clear();
    harness.addItems.mockReset();
    harness.addDataOpts = null;
    harness.selectedGraph = "primary";
    harness.selectedTab = "trace";
    harness.validatedFilters = {
      primaryTraceFilter: [traceSystemFilter],
      primarySpanFilter: [spanSystemFilter],
    };
    harness.traceStore.reset();
    harness.spanStore.reset();
    useObserveEnvironmentStore.setState({ environment: "staging" });
  });
  afterEach(() => {
    useObserveEnvironmentStore.setState({ environment: ALL_ENVIRONMENTS });
  });

  it("adds every matching trace to the queue within the picked environment", async () => {
    const user = userEvent.setup();
    await renderView();
    await addAllMatchingToQueue(user, "Header select all traces");

    const selection = lastQueueSelection();
    expect(selection).toMatchObject({
      mode: "filter",
      source_type: "trace",
      project_id: "project-1",
      exclude_ids: ["trace-excluded"],
    });
    expect(selection.filter).toContainEqual(traceSystemFilter);
    expect(environmentFilters(selection.filter)).toEqual([STAGING]);
  });

  it("adds every matching span to the queue within the picked environment", async () => {
    harness.selectedTab = "spans";
    const user = userEvent.setup();
    await renderView();
    await addAllMatchingToQueue(user, "Header select all spans");

    const selection = lastQueueSelection();
    expect(selection).toMatchObject({
      mode: "filter",
      source_type: "observation_span",
      project_id: "project-1",
    });
    expect(selection.filter).toContainEqual(spanSystemFilter);
    expect(environmentFilters(selection.filter)).toEqual([STAGING]);
  });

  it("replaces a stale environment filter rather than sending two", async () => {
    harness.validatedFilters = {
      primaryTraceFilter: [traceSystemFilter, environmentFilter("production")],
      primarySpanFilter: [spanSystemFilter],
    };
    const user = userEvent.setup();
    await renderView();
    await addAllMatchingToQueue(user, "Header select all traces");

    expect(environmentFilters(lastQueueSelection().filter)).toEqual([STAGING]);
  });

  it.each([
    ["trace", "Header select all traces", "traces", traceSystemFilter],
    ["spans", "Header select all spans", "spans", spanSystemFilter],
  ])(
    "hands the dataset sheet a select-all %s source within the picked environment",
    async (tab, selectAllLabel, sourceKind, systemFilter) => {
      harness.selectedTab = tab;
      const user = userEvent.setup();
      await renderView();
      await user.click(
        await screen.findByRole("button", { name: selectAllLabel }),
      );

      const [addToDataset] = await screen.findAllByRole("button", {
        name: /add to dataset/i,
        hidden: true,
      });
      fireEvent.click(addToDataset);

      const source = harness.addDataOpts?.source;
      expect(source).toMatchObject({
        kind: "traces",
        project_id: "project-1",
        select_all: true,
        source_kind: sourceKind,
      });
      expect(source.filters).toContainEqual(systemFilter);
      expect(environmentFilters(source.filters)).toEqual([STAGING]);
    },
  );

  it("sends the unnarrowed filters when every environment is picked", async () => {
    useObserveEnvironmentStore.setState({ environment: ALL_ENVIRONMENTS });
    const user = userEvent.setup();
    await renderView();
    await addAllMatchingToQueue(user, "Header select all traces");

    expect(environmentFilters(lastQueueSelection().filter)).toEqual([]);
  });
});
