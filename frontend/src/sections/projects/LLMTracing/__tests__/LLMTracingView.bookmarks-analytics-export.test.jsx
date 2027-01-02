/* eslint-disable react/prop-types */
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";

const mocks = vi.hoisted(() => ({
  navigate: vi.fn(),
  onAddEvaluators: null,
  axiosGet: vi.fn(),
  axiosPost: vi.fn(),
  axiosPatch: vi.fn(),
  readQuery: vi.fn(),
  agGridProps: null,
  agGridInstances: new Map(),
  callLogsGridProps: null,
  urlState: {},
  emptyArray: [],
  projectDetail: { id: "project-1", name: "Demo", source: "observe" },
  savedViews: { custom_views: [] },
  queues: { results: [] },
  inventory: { attributes: [], isLoading: false },
  agentGraph: { data: null, isLoading: false, isError: false },
  workspace: {
    currentWorkspaceId: "ws-1",
    currentWorkspaceRole: "workspace_admin",
  },
  auth: { role: "Admin", user: { id: "u1" } },
  params: { observeId: "project-1" },
  mutation: { mutate: vi.fn(), isPending: false },
  observeHeader: {
    activeViewConfig: null,
    registerGetViewConfig: vi.fn(),
    setActiveViewConfig: vi.fn(),
    setHeaderConfig: vi.fn(),
  },
}));

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => mocks.auth,
}));

vi.mock("react-helmet-async", () => ({ Helmet: () => null }));

vi.mock("react-router", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
  useParams: () => mocks.params,
}));

vi.mock("react-router-dom", async (importOriginal) => ({
  ...(await importOriginal()),
  useNavigate: () => mocks.navigate,
  useParams: () => mocks.params,
}));

vi.mock("src/routes/hooks/use-url-state", async () => {
  const ReactModule = await import("react");
  return {
    useUrlState: (key, defaultValue) => {
      const [val, setVal] = ReactModule.useState(() => {
        if (key in mocks.urlState) return mocks.urlState[key];
        return key === "selectedTab" ? "trace" : defaultValue;
      });
      const reset = ReactModule.useCallback(
        () => setVal(defaultValue),
        [defaultValue],
      );
      return [val, setVal, reset];
    },
  };
});

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => mocks.axiosGet(...args),
      post: (...args) => mocks.axiosPost(...args),
      patch: (...args) => mocks.axiosPatch(...args),
    },
    readQuery: (...args) => mocks.readQuery(...args),
  };
});

vi.mock("src/sections/project/context/ObserveHeaderContext", () => ({
  useObserveHeader: () => mocks.observeHeader,
}));

vi.mock("src/api/project/project-detail", () => ({
  useGetProjectDetails: () => ({ data: mocks.projectDetail }),
}));

vi.mock("src/api/project/saved-views", async (importOriginal) => ({
  ...(await importOriginal()),
  useGetSavedViews: () => ({ data: mocks.savedViews }),
  useUpdateSavedView: () => mocks.mutation,
  useCreateSavedView: () => mocks.mutation,
  useDeleteSavedView: () => mocks.mutation,
  useReorderSavedViews: () => mocks.mutation,
  useUpdateWorkspaceSavedView: () => mocks.mutation,
}));

vi.mock("src/api/project/replay-sessions", () => ({
  useCreateReplaySessions: () => mocks.mutation,
}));

vi.mock("src/api/project/agent-graph", () => ({
  useAgentGraph: () => mocks.agentGraph,
}));

vi.mock("src/api/annotation-queues/annotation-queues", () => ({
  useAnnotationQueuesList: () => ({ data: mocks.queues, isLoading: false }),
  useAddQueueItems: () => mocks.mutation,
}));

vi.mock("src/sections/annotations/queues/create-queue-drawer", () => ({
  default: () => null,
}));

vi.mock("src/sections/projects/UsersView/useProjectFilterField", () => ({
  default: () => null,
}));

vi.mock("../GraphSection/PrimaryGraph", () => ({
  default: ({ filters }) => (
    <div data-testid="chart-filters">{JSON.stringify(filters)}</div>
  ),
}));

vi.mock("src/hooks/useDashboards", async (importOriginal) => ({
  ...(await importOriginal()),
  useDashboardFilterValues: () => ({ data: mocks.emptyArray }),
}));

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => mocks.workspace,
}));

vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => true,
}));

vi.mock("src/hooks/useCapabilities", async (original) => ({
  ...(await original()),
  useFeatureDenied: () => false,
}));

vi.mock("src/components/iconify", () => ({ default: () => null }));

vi.mock("../InstantEval/EvaluateMenu", async (importOriginal) => {
  const { default: EvaluateMenu } = await importOriginal();
  return {
    default: (props) => {
      mocks.onAddEvaluators = props.onAddEvaluators;
      return <EvaluateMenu {...props} />;
    },
  };
});

vi.mock("../TraceFilterPanel", () => ({ default: () => null }));
vi.mock("../BulkActionsBar", () => ({ default: () => null }));
vi.mock("../DisplayPanel", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));

vi.mock("../useCursorAttributeInventory", () => ({
  useCursorAttributeInventory: () => mocks.inventory,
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
        validatedFilters: mocks.emptyArray,
        dateFilter,
        setDateFilter,
      };
    },
  };
});

vi.mock("src/sections/agents/CallLogs/CallLogsGrid", async () => {
  const ReactModule = await import("react");
  return {
    default: ReactModule.forwardRef(function MockCallLogsGrid(props) {
      // The compare grid passes hideDrawer; keep the primary grid's props.
      if (!props.hideDrawer) mocks.callLogsGridProps = props;
      return null;
    }),
  };
});

vi.mock("../LLMTracingTraceDetailDrawer", () => ({ default: () => null }));
vi.mock("src/styles/clean-data-table.css", () => ({}));
vi.mock("src/hooks/use-ag-theme", async (importOriginal) => ({
  ...(await importOriginal()),
  useAgThemeWith: () => ({}),
}));
vi.mock(
  "src/components/ComplexFilter/QuickFilterComponents/NumberQuickFilterPopover/NumberQuickFilterPopover",
  () => ({ default: () => null }),
);

vi.mock("ag-grid-react", async (importOriginal) => {
  const ReactModule = await import("react");
  const AgGridReact = ReactModule.forwardRef(
    function MockAgGridReact(props, ref) {
      // Suspense can discard a render before the grid ever mounts.
      const instanceKey = ReactModule.useRef({});
      ReactModule.useLayoutEffect(() => {
        const key = instanceKey.current;
        mocks.agGridProps = props;
        mocks.agGridInstances.set(key, props);
        return () => {
          mocks.agGridInstances.delete(key);
        };
      }, [props]);
      ReactModule.useImperativeHandle(ref, () => ({ api: null }), []);
      return <div data-testid="mock-ag-grid" />;
    },
  );
  return { ...(await importOriginal()), AgGridReact };
});

import { ASK_SEED_PARAM, readHandoff } from "../../observeHandoff";
import TraceGrid from "../TraceGrid";
import LLMTracingView from "../LLMTracingView";
import { TRACE_BOOKMARK_COLUMN_ID } from "../Renderers/bookmarkColumn";
import {
  FILTER_FOR_ERRORS,
  FILTER_FOR_HAS_EVAL,
  FILTER_FOR_NON_ANNOTATED,
} from "../common";
import { useLLMTracingStore, useTraceGridStore } from "../states";
import { APP_CONSTANTS } from "src/utils/constants";
import ObserveTabBar from "src/components/observe-tabs/ObserveTabBar";
import { dashboardRoutes } from "src/routes/sections/dashboard";

const setDesktopViewport = () => {
  vi.stubGlobal("innerWidth", 1440);
  vi.stubGlobal(
    "matchMedia",
    vi.fn((query) => {
      const max = /max-width:\s*([\d.]+)px/.exec(query);
      const min = /min-width:\s*([\d.]+)px/.exec(query);
      const matches =
        (!max || 1440 <= Number(max[1])) && (!min || 1440 >= Number(min[1]));
      return {
        matches,
        media: query,
        addListener: vi.fn(),
        removeListener: vi.fn(),
        addEventListener: vi.fn(),
        removeEventListener: vi.fn(),
      };
    }),
  );
};

beforeEach(() => {
  setDesktopViewport();
  mocks.navigate.mockReset();
  mocks.onAddEvaluators = null;
  mocks.axiosGet.mockReset();
  mocks.axiosPost.mockReset();
  mocks.axiosPatch.mockReset();
  mocks.readQuery.mockReset();
  mocks.agGridProps = null;
  mocks.agGridInstances.clear();
  // The default view restores Compare and display toggles on the next mount.
  localStorage.removeItem("observe-display-u1-ws-1-project-1");
  mocks.callLogsGridProps = null;
  mocks.urlState = {};
  mocks.observeHeader.setHeaderConfig.mockClear();
  mocks.axiosGet.mockResolvedValue({ data: { result: [] } });
  mocks.readQuery.mockResolvedValue({
    data: {
      result: {
        table: [],
        config: [],
        metadata: { total_rows: 0 },
      },
    },
  });
  act(() => useLLMTracingStore.setState({ traceDetailDrawerOpen: null }));
});

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
});

describe("Trace Bookmarks mounted in TraceGrid", () => {
  it("mounts TRACE_BOOKMARK_COLUMN and patches /tracer/trace/{id}/bookmark/ without opening drawer", async () => {
    const user = userEvent.setup();
    mocks.axiosPatch.mockResolvedValueOnce({
      data: {
        result: { id: "trace-1", project_id: "project-1", bookmarked: true },
      },
    });

    render(
      <TraceGrid
        columns={[{ id: "trace_name", name: "Name", isVisible: true }]}
        setColumns={vi.fn()}
        filters={[]}
        extraFilters={[]}
        metricFilters={[]}
        hasEvalFilter={false}
        cellHeight="Short"
        compareType="primary"
        projectId="project-1"
        setFilters={vi.fn()}
        setExtraFilters={vi.fn()}
        setFilterOpen={vi.fn()}
        setLoading={vi.fn()}
        enabled={false}
        hideDetailDrawer
      />,
    );

    const bookmarkCol = mocks.agGridProps.columnDefs.find(
      (col) => col.colId === TRACE_BOOKMARK_COLUMN_ID,
    );
    expect(bookmarkCol).toBeDefined();
    expect(mocks.agGridProps.context?.projectId).toBe("project-1");

    const setData = vi.fn();
    const row = {
      trace_id: "trace-1",
      project_id: "project-1",
      bookmarked: false,
    };
    const BookmarkCell = bookmarkCol.cellRenderer;
    render(
      <BookmarkCell
        data={row}
        node={{ data: row, setData }}
        context={mocks.agGridProps.context}
      />,
    );

    const starBtn = screen.getByRole("button", { name: "Bookmark trace" });
    await user.click(starBtn);

    await waitFor(() => {
      expect(mocks.axiosPatch).toHaveBeenCalledWith(
        "/tracer/trace/trace-1/bookmark/",
        { bookmarked: true },
        { params: { project_id: "project-1" } },
      );
    });
    expect(setData).toHaveBeenCalledWith({ ...row, bookmarked: true });

    mocks.agGridProps.onCellClicked({
      node: { id: "trace-1" },
      column: { getColId: () => TRACE_BOOKMARK_COLUMN_ID },
      data: row,
    });
    expect(useLLMTracingStore.getState().traceDetailDrawerOpen).toBeNull();
  });

  it("passes bookmarked=true to /tracer/trace/list_traces_of_session/ when bookmarkedOnly is enabled", async () => {
    render(
      <TraceGrid
        columns={[]}
        setColumns={vi.fn()}
        filters={[]}
        extraFilters={[]}
        metricFilters={[]}
        hasEvalFilter={false}
        cellHeight="Short"
        compareType="primary"
        projectId="project-1"
        bookmarkedOnly
        setFilters={vi.fn()}
        setExtraFilters={vi.fn()}
        setFilterOpen={vi.fn()}
        setLoading={vi.fn()}
        enabled
        hideDetailDrawer
      />,
    );

    await act(async () => {
      await mocks.agGridProps.serverSideDatasource.getRows({
        request: { startRow: 0, endRow: 30 },
        api: { isDestroyed: () => false },
        success: vi.fn(),
        fail: vi.fn(),
      });
    });

    expect(mocks.readQuery).toHaveBeenCalledWith(
      "/tracer/trace/list_traces_of_session/",
      expect.objectContaining({
        params: expect.objectContaining({
          project_id: "project-1",
          bookmarked: true,
        }),
      }),
    );
  });

  it("selects only explicit loaded bookmarked row IDs on header select-all instead of inverted filter select-all", () => {
    act(() =>
      useTraceGridStore.setState({ selectAll: false, toggledNodes: [] }),
    );
    render(
      <TraceGrid
        columns={[]}
        setColumns={vi.fn()}
        filters={[]}
        extraFilters={[]}
        metricFilters={[]}
        hasEvalFilter={false}
        cellHeight="Short"
        compareType="primary"
        projectId="project-1"
        bookmarkedOnly
        setFilters={vi.fn()}
        setExtraFilters={vi.fn()}
        setFilterOpen={vi.fn()}
        setLoading={vi.fn()}
        enabled={false}
        hideDetailDrawer
      />,
    );

    let ssState = { selectAll: false, toggledNodes: [] };
    const loadedRows = [
      { id: "trace-bookmarked-1", data: { trace_id: "trace-bookmarked-1" } },
    ];
    const api = {
      isDestroyed: () => false,
      selectAll: vi.fn(),
      deselectAll: vi.fn(() => {
        ssState = { selectAll: false, toggledNodes: [] };
      }),
      forEachNode: (cb) => loadedRows.forEach(cb),
      getServerSideSelectionState: () => ssState,
      setServerSideSelectionState: vi.fn((next) => {
        ssState = next;
      }),
      getSelectedNodes: () => [],
    };

    // Clicking the selection header selects only the 1 loaded bookmarked trace explicitly.
    act(() => {
      mocks.agGridProps.onColumnHeaderClicked({
        column: { colId: APP_CONSTANTS.AG_GRID_SELECTION_COLUMN },
        api,
      });
    });

    expect(api.selectAll).not.toHaveBeenCalled();
    expect(api.setServerSideSelectionState).toHaveBeenCalledWith({
      selectAll: false,
      toggledNodes: ["trace-bookmarked-1"],
    });
    expect(useTraceGridStore.getState()).toMatchObject({
      selectAll: false,
      toggledNodes: ["trace-bookmarked-1"],
    });

    // Even if AG Grid header checkbox fires onSelectionChanged with selectAll: true,
    // TraceGrid converts it immediately to explicit loaded bookmarked IDs.
    ssState = { selectAll: true, toggledNodes: [] };
    act(() => {
      mocks.agGridProps.onSelectionChanged({ api });
    });

    expect(api.setServerSideSelectionState).toHaveBeenLastCalledWith({
      selectAll: false,
      toggledNodes: ["trace-bookmarked-1"],
    });
    expect(useTraceGridStore.getState()).toMatchObject({
      selectAll: false,
      toggledNodes: ["trace-bookmarked-1"],
    });

    // Clicking the header a second time deselects all loaded bookmarked rows.
    act(() => {
      mocks.agGridProps.onColumnHeaderClicked({
        column: { colId: APP_CONSTANTS.AG_GRID_SELECTION_COLUMN },
        api,
      });
    });
    expect(api.deselectAll).toHaveBeenCalled();
    expect(useTraceGridStore.getState()).toMatchObject({
      selectAll: false,
      toggledNodes: [],
    });
  });
});

describe("LLMTracingView mounts Bookmarked filter, Annotation scores, and Bulk Export", () => {
  const viewReady = { timeout: 5000 };
  const waitForToolbar = () =>
    screen.findByRole("button", { name: "Display" }, viewReady);

  const renderTracingView = () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    return renderWithRouter(
      <QueryClientProvider client={queryClient}>
        <LLMTracingView />
      </QueryClientProvider>,
      { route: "/dashboard/observe/project-1/llm-tracing" },
    );
  };

  it("renders the Bookmarked toggle in LLMTracingView and toggles it", async () => {
    const user = userEvent.setup();
    renderTracingView();

    await waitForToolbar();
    const bookmarkedBtn = screen.getByRole("button", { name: "Bookmarked" });
    expect(bookmarkedBtn).toHaveAttribute("aria-pressed", "false");

    await user.click(bookmarkedBtn);
    expect(bookmarkedBtn).toHaveAttribute("aria-pressed", "true");
  });

  const checkSpans = async (active, truncated = false) => {
    expect(screen.getByRole("button", { name: "Bookmarked" })).toHaveAttribute(
      "aria-pressed",
      String(active),
    );
    mocks.readQuery.mockResolvedValue({
      data: {
        status: true,
        result: {
          table: [],
          config: [],
          metadata: { total_rows: 0, bookmark_filter_truncated: truncated },
        },
      },
    });
    const spanGrids = () =>
      Array.from(mocks.agGridInstances.values()).filter(
        (grid) =>
          grid.context?.entityType === "span" && grid.serverSideDatasource,
      );
    await waitFor(() => expect(spanGrids()).toHaveLength(2), viewReady);
    mocks.readQuery.mockClear();
    await act(async () => {
      await Promise.all(
        spanGrids().map((grid) =>
          grid.serverSideDatasource.getRows({
            request: { startRow: 0, endRow: 30 },
            api: { isDestroyed: () => false, forEachNode: vi.fn() },
            success: vi.fn(),
            fail: vi.fn(),
          }),
        ),
      );
    });
    const calls = mocks.readQuery.mock.calls.filter(
      ([url]) => url === "/tracer/observation-span/list_spans_observe/",
    );
    expect(calls).toHaveLength(1);
    const { params } = calls[0][1];
    expect(params).not.toHaveProperty("bookmarked");
    expect(JSON.parse(params.filters)).toEqual(active ? [bookmarkFilter] : []);
  };

  it("filters the comparison grid and both span charts", async () => {
    const user = userEvent.setup();
    mocks.urlState = {
      selectedTab: "spans",
      bookmarked: true,
      showCompare: true,
    };
    renderTracingView();
    const comparison = await screen.findByRole(
      "tab",
      { name: "Comparison Graph" },
      viewReady,
    );
    await user.click(comparison);
    expect(comparison).toHaveAttribute("aria-selected", "true");
    await checkSpans(true, true);
    expect(
      await screen.findByText(/Showing spans from the 5,000/, {}, viewReady),
    ).toBeInTheDocument();
    await waitFor(() => {
      const charts = screen.getAllByTestId("chart-filters");
      expect(charts).toHaveLength(2);
      for (const chart of charts) {
        expect(JSON.parse(chart.textContent)).toEqual([bookmarkFilter]);
      }
    }, viewReady);
    await user.click(screen.getByRole("button", { name: "Bookmarked" }));
    await checkSpans(false);
    expect(screen.queryByText(/Showing spans from the 5,000/)).toBeNull();
    for (const chart of screen.getAllByTestId("chart-filters")) {
      expect(JSON.parse(chart.textContent)).toEqual([]);
    }
  });

  it("blocks evaluator drafts for bookmarked traces", async () => {
    const user = userEvent.setup();
    mocks.urlState = { selectedTab: "trace", bookmarked: true };
    renderTracingView();
    await waitForToolbar();
    await user.click(screen.getByRole("button", { name: "Evaluate" }));
    const add = await screen.findByRole("menuitem", { name: /Add evaluators/ });
    expect(add).toHaveAttribute("aria-disabled", "true");
    expect(add).toHaveTextContent(
      "Turn off Bookmarked to add evaluators. Saved tasks cannot filter by bookmark.",
    );

    const draftKeys = () =>
      Object.keys(localStorage).filter((key) => key.startsWith("task-draft-"));
    const before = draftKeys();
    fireEvent.click(add);
    act(() => mocks.onAddEvaluators());
    expect(draftKeys()).toEqual(before);
    expect(mocks.navigate).not.toHaveBeenCalled();
  });

  it("opens a trace evaluator draft after turning off Bookmarked", async () => {
    const user = userEvent.setup();
    mocks.urlState = { selectedTab: "trace", bookmarked: true };
    renderTracingView();
    await waitForToolbar();
    const star = screen.getByRole("button", { name: "Bookmarked" });
    await user.click(star);
    expect(star).toHaveAttribute("aria-pressed", "false");
    await user.click(screen.getByRole("button", { name: "Evaluate" }));
    const add = await screen.findByRole("menuitem", { name: /Add evaluators/ });
    expect(add).not.toHaveAttribute("aria-disabled", "true");
    await user.click(add);

    expect(mocks.navigate).toHaveBeenCalledTimes(1);
    const url = new URL(
      mocks.navigate.mock.lastCall[0],
      window.location.origin,
    );
    expect(url.pathname).toBe("/dashboard/tasks/create");
    const key = `task-draft-${url.searchParams.get("draft")}`;
    const draft = JSON.parse(localStorage.getItem(key));
    localStorage.removeItem(key);
    expect(draft.values).toMatchObject({
      project: "project-1",
      rowType: "traces",
      filters: [],
    });
  });

  it("hands Bookmarked to Ask and blocks unscoped evaluators", async () => {
    const user = userEvent.setup();
    mocks.urlState = { selectedTab: "spans", bookmarked: true };
    renderTracingView();
    await waitForToolbar();
    await user.click(screen.getByRole("button", { name: "Evaluate" }));
    const add = await screen.findByRole("menuitem", { name: /Add evaluators/ });
    expect(add).toHaveAttribute("aria-disabled", "true");
    expect(add).toHaveTextContent("Turn off Bookmarked");
    await user.click(screen.getByRole("menuitem", { name: /Ask a question/ }));
    const url = new URL(
      mocks.navigate.mock.lastCall[0],
      window.location.origin,
    );
    expect(readHandoff(url.searchParams.get(ASK_SEED_PARAM))).toMatchObject({
      unit: "spans",
      filters: [bookmarkFilter],
    });
  });

  it.each([true, false])(
    "keeps Bookmarked %s across Trace and Spans and scopes the span request",
    async (enabled) => {
      const user = userEvent.setup();
      renderTracingView();
      const bookmark = () => screen.getByRole("button", { name: "Bookmarked" });
      const tab = (name) => {
        const group = screen.getByRole("group", { name: "Group traces by" });
        return within(group).getByRole("button", { name });
      };
      const switchTo = async (name) => {
        await user.click(tab(name));
        expect(tab(name)).toHaveAttribute("aria-pressed", "true");
      };
      await waitForToolbar();
      if (enabled) await user.click(bookmark());
      await switchTo("Spans");
      await checkSpans(enabled);
      await switchTo("Trace");
      expect(bookmark()).toHaveAttribute("aria-pressed", String(enabled));
      await switchTo("Spans");
      await user.click(bookmark());
      await checkSpans(!enabled);
      await switchTo("Trace");
      expect(bookmark()).toHaveAttribute("aria-pressed", String(!enabled));
    },
  );

  it("mounts the Bulk Export entry point in LLMTracingView wired to /tracer/bulk-exports/ and /tracer/export-schedules/", async () => {
    const user = userEvent.setup();
    mocks.axiosPost.mockResolvedValueOnce({
      data: { id: "job-1", status: "queued" },
    });
    mocks.axiosGet.mockResolvedValue({ data: { results: [] } });

    renderTracingView();

    await waitForToolbar();
    const exportBtn = screen.getByRole("button", { name: "Export" });
    await user.click(exportBtn);

    const exportAllBtn = await screen.findByRole("button", {
      name: "Export all rows",
    });
    await user.click(exportAllBtn);

    await waitFor(() => {
      expect(mocks.axiosPost).toHaveBeenCalledWith("/tracer/bulk-exports/", {
        project_id: "project-1",
        row_type: "traces",
        format: "csv",
        filters: { filters: [], attribute_keys: [] },
      });
    });

    const manageSchedulesBtn = screen.getByRole("button", {
      name: "Manage schedules",
    });
    await user.click(manageSchedulesBtn);

    await waitFor(() => {
      expect(mocks.axiosGet).toHaveBeenCalledWith("/tracer/export-schedules/", {
        params: { project_id: "project-1" },
      });
    });
    expect(screen.getByText("Export schedules")).toBeInTheDocument();
  });

  it("hands the header the same span filters its own export sends", async () => {
    const user = userEvent.setup();
    mocks.urlState = { selectedTab: "spans", hasEvalFilter: true };
    mocks.observeHeader.setHeaderConfig.mockClear();
    mocks.axiosPost.mockResolvedValueOnce({
      data: { id: "job-2", status: "queued" },
    });
    try {
      renderTracingView();
      await user.click(await screen.findByRole("button", { name: "Export" }));
      await user.click(
        await screen.findByRole("button", { name: "Export all rows" }),
      );
      const hasEval = {
        column_id: "has_eval",
        filter_config: {
          filter_type: "boolean",
          filter_op: "equals",
          filter_value: true,
        },
      };
      await waitFor(() =>
        expect(mocks.axiosPost).toHaveBeenCalledWith("/tracer/bulk-exports/", {
          project_id: "project-1",
          row_type: "spans",
          format: "csv",
          filters: { filters: [hasEval] },
        }),
      );
      expect(
        mocks.observeHeader.setHeaderConfig.mock.lastCall[0],
      ).toMatchObject({ selectedTab: "spans", filterSpan: [hasEval] });
    } finally {
      mocks.urlState = {};
    }
  });

  it("exposes Annotation scores from LLMTracingView Evaluate menu, ObserveTabBar, and dashboard routes", async () => {
    const user = userEvent.setup();
    renderTracingView();

    const evalBtn = await screen.findByRole("button", { name: "Evaluate" });
    await user.click(evalBtn);
    const scoreAnalyticsItem = await screen.findByRole("menuitem", {
      name: /^Annotation scores/,
    });
    expect(screen.queryByText(/score analytics/i)).toBeNull();
    await user.click(scoreAnalyticsItem);

    expect(mocks.navigate).toHaveBeenCalledWith(
      "/dashboard/observe/project-1/score-analytics?tab=score-analytics",
    );

    cleanup();

    const onTabChange = vi.fn();
    renderWithRouter(
      <ObserveTabBar
        projectId="project-1"
        activeTab="traces"
        onTabChange={onTabChange}
      />,
      { route: "/dashboard/observe/project-1/llm-tracing" },
    );
    const tabBtn = screen.getByRole("tab", { name: /^Annotation scores/ });
    fireEvent.click(tabBtn);
    expect(onTabChange).toHaveBeenCalledWith("score-analytics");

    const [dashboardRoute] = dashboardRoutes(null, null, { isCloud: false });
    const observeRoute = dashboardRoute.children.find(
      (child) => child.path === "observe/:observeId",
    );
    const scoreRoute = observeRoute?.children?.find(
      (child) => child.path === "score-analytics",
    );
    expect(scoreRoute).toBeDefined();
  });

  const bookmarkFilter = {
    column_id: "trace_bookmarked",
    filter_config: {
      filter_type: "boolean",
      filter_op: "equals",
      filter_value: true,
    },
  };
  const allToggles = {
    hasEvalFilter: true,
    showErrors: true,
    showNonAnnotated: true,
    bookmarked: true,
  };
  const toggleFilters = [
    FILTER_FOR_HAS_EVAL,
    FILTER_FOR_ERRORS,
    FILTER_FOR_NON_ANNOTATED,
  ];

  const lastHeaderConfig = () =>
    mocks.observeHeader.setHeaderConfig.mock.lastCall?.[0];

  const postBulkExport = async (user) => {
    await user.click(screen.getByRole("button", { name: "Export" }));
    await user.click(
      await screen.findByRole("button", { name: "Export all rows" }),
    );
    await waitFor(() =>
      expect(mocks.axiosPost).toHaveBeenCalledWith(
        "/tracer/bulk-exports/",
        expect.anything(),
      ),
    );
    return mocks.axiosPost.mock.calls.find(
      ([url]) => url === "/tracer/bulk-exports/",
    )[1];
  };

  it("gives the header CSV export the trace grid's list scope", async () => {
    const user = userEvent.setup();
    mocks.urlState = { ...allToggles };
    mocks.axiosPost.mockResolvedValueOnce({
      data: { id: "job-1", status: "queued" },
    });
    renderTracingView();
    await waitForToolbar();

    await waitFor(() =>
      expect(lastHeaderConfig()?.filterTrace).toEqual(toggleFilters),
    );
    const header = lastHeaderConfig();

    mocks.readQuery.mockClear();
    const traceGrids = Array.from(mocks.agGridInstances.values()).filter(
      (props) =>
        props?.context?.entityType === "trace" && props.serverSideDatasource,
    );
    await act(async () => {
      await Promise.all(
        traceGrids.map((props) =>
          props.serverSideDatasource.getRows({
            request: { startRow: 0, endRow: 30 },
            api: { isDestroyed: () => false },
            success: vi.fn(),
            fail: vi.fn(),
          }),
        ),
      );
    });
    const listCalls = mocks.readQuery.mock.calls.filter(
      ([url]) => url === "/tracer/trace/list_traces_of_session/",
    );
    expect(listCalls).toHaveLength(1);
    const gridParams = listCalls[0][1].params;
    expect(JSON.parse(gridParams.filters)).toEqual(header.filterTrace);
    expect(gridParams.bookmarked).toBe(true);

    const body = await postBulkExport(user);
    expect(body.row_type).toBe("traces");
    expect(body.filters.filters).toEqual(header.filterTrace);
    expect(body.filters.bookmarked).toBe(true);
  });

  it("gives the header the spans list scope on the Spans tab", async () => {
    const user = userEvent.setup();
    mocks.urlState = { ...allToggles, selectedTab: "spans" };
    mocks.axiosPost.mockResolvedValueOnce({
      data: { id: "job-1", status: "queued" },
    });
    renderTracingView();
    await waitForToolbar();

    await waitFor(() => {
      expect(lastHeaderConfig()?.selectedTab).toBe("spans");
      expect(lastHeaderConfig()?.filterSpan).toEqual([
        bookmarkFilter,
        ...toggleFilters,
      ]);
    });
    const header = lastHeaderConfig();

    const body = await postBulkExport(user);
    expect(body.row_type).toBe("spans");
    expect(body.filters).toEqual({ filters: header.filterSpan });
  });

  it("gives the header CSV export the call grid's list scope on a simulator project", async () => {
    mocks.urlState = {
      hasEvalFilter: true,
      showErrors: true,
      showNonAnnotated: true,
    };
    mocks.projectDetail = { ...mocks.projectDetail, source: "simulator" };
    const byJson = (filters) =>
      filters.map((filter) => JSON.stringify(filter)).sort();
    try {
      renderTracingView();

      await waitFor(() => {
        expect(mocks.callLogsGridProps?.params?.filters).toBeDefined();
        expect(lastHeaderConfig()?.filterTrace).toEqual(
          expect.arrayContaining(toggleFilters),
        );
      });
      const header = lastHeaderConfig();
      const gridFilters = JSON.parse(mocks.callLogsGridProps.params.filters);
      expect(byJson(header.filterTrace)).toEqual(byJson(gridFilters));
    } finally {
      mocks.projectDetail = { id: "project-1", name: "Demo", source: "observe" };
    }
  });
});
