import React from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import axios from "src/utils/axios";
import { enqueueSnackbar } from "notistack";
import ObserveHeader from "../ObserveHeader";
import { ObserveHeaderContext } from "src/sections/project/context/ObserveHeaderContext";
import { topicParamOf } from "src/sections/topics/explore/topicFilterStore";
import {
  FOCUS_LIST_REFRESH_MIN_GAP_MS,
  OBSERVE_LIST_REFRESH_EVENT,
  OBSERVE_PAGE_CHANGED_EVENT,
  PASSIVE_LIST_REFRESH_INTERVAL_MS,
  resetPassiveListRefreshThrottle,
} from "../observeEvents";

const h = vi.hoisted(() => ({
  invalidateQueries: vi.fn(),
  useMutation: vi.fn(),
  getStorage: vi.fn(() => false),
  setStorage: vi.fn(),
  observeId: "project-1",
  pathname: "/dashboard/observe/project-1/llm-tracing",
  configureProps: null,
  projectDetail: { source: "traces" },
  projectDetailIsPlaceholder: false,
}));

// The real module stays under the stubs: QueryClient is constructed when
// the capability hooks load, through the header's Project changes link.
vi.mock("@tanstack/react-query", async (importOriginal) => ({
  ...(await importOriginal()),
  keepPreviousData: (prev) => prev,
  useMutation: h.useMutation,
  useQuery: () => ({
    data: { items: [], total: 0 },
    isLoading: false,
    isError: false,
  }),
  useQueryClient: () => ({ invalidateQueries: h.invalidateQueries }),
}));

vi.mock("react-router", () => ({
  useNavigate: () => vi.fn(),
  useParams: () => ({ observeId: h.observeId }),
  useLocation: () => ({ pathname: h.pathname }),
}));

vi.mock("src/hooks/use-local-storage", () => ({
  getStorage: h.getStorage,
  setStorage: h.setStorage,
}));
vi.mock("src/routes/hooks/use-url-state", () => ({
  useUrlState: (_key, initial) => [initial, vi.fn()],
}));
vi.mock("src/hooks/use-debounce", () => ({ useDebounce: (value) => value }));
vi.mock("src/auth/hooks/use-auth-context", () => ({
  useSafeAuthContext: () => ({ authenticated: true, role: "Owner" }),
}));
vi.mock("src/api/project/project-detail", () => ({
  projectDetailQueryKey: (id) => ["project-detail", id],
  useGetProjectDetails: () => ({
    data: h.projectDetail,
    isPlaceholderData: h.projectDetailIsPlaceholder,
  }),
}));
vi.mock("../LLMTracing/common", () => ({
  PROJECT_SWITCHER_LIMIT: 50,
  useProjectList: () => ({ data: [], isLoading: false }),
  useProjectSwitcherPage: () => ({
    data: { projects: [] },
    isLoading: false,
    isFetching: false,
    isPlaceholderData: false,
  }),
  DOC_LINKS: {
    llmTracing: "https://example.test/tracing",
    sessions: "https://example.test/sessions",
    users: "https://example.test/users",
  },
}));
vi.mock("../LLMTracing/states", () => ({
  resetTraceGridStore: vi.fn(),
  resetSpanGridStore: vi.fn(),
  useLLMTracingStore: {
    getState: () => ({
      resetStates: vi.fn(),
      initUrlState_traceDetailDrawerOpen: vi.fn(),
      initUrlState_spanDetailDrawerOpen: vi.fn(),
    }),
  },
}));
vi.mock("src/utils/axios", () => ({
  default: { get: vi.fn() },
  endpoints: {
    project: {
      getTraceForObserveExport: "/tracer/trace/get_trace_export_data/",
      getSpansForObserveExport:
        "/tracer/observation-span/get_spans_export_data/",
      projectSessionListExport:
        "/tracer/trace-session/get_trace_session_export_data/",
    },
  },
}));
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: vi.fn(),
}));
vi.mock("src/components/iconify", () => ({
  default: ({ icon }) => <span data-testid={icon} />,
}));
vi.mock("src/components/tooltip/CustomTooltip", () => {
  const MockTooltip = ({ children }) => children;
  MockTooltip.propTypes = { children: PropTypes.node };
  return { default: MockTooltip };
});
vi.mock("../SharedComponents", () => {
  const MockObserveIconButton = ({ children, ...props }) => (
    <button type="button" {...props}>
      {children}
    </button>
  );
  MockObserveIconButton.propTypes = { children: PropTypes.node };
  return { ObserveIconButton: MockObserveIconButton };
});
// The Automation rules button has its own test (ObserveHeader.automation-rules).
vi.mock("src/sections/project/useObserveProjectPermissions", () => ({
  default: () => ({ canEdit: false, canDelete: false }),
}));
vi.mock("src/components/share-dialog", () => ({ ShareDialog: () => null }));
vi.mock("src/sections/project/TagEditor", () => ({ default: () => null }));
vi.mock("../../project-detail/ConfigureProject", () => ({
  default: (props) => {
    h.configureProps = props;
    return null;
  },
}));
vi.mock("src/components/FormSearchField/FormSearchField", () => ({
  default: () => null,
}));

const renderHeader = (refreshData = vi.fn()) => {
  render(<ObserveHeader text="LLM Tracing" refreshData={refreshData} />);
  return refreshData;
};

describe("ObserveHeader exact aggregation refresh state", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.useMutation.mockReturnValue({ mutate: vi.fn(), isPending: false });
    h.getStorage.mockReturnValue(false);
    h.observeId = "project-1";
    h.pathname = "/dashboard/observe/project-1/llm-tracing";
    h.projectDetail = { source: "traces" };
    h.projectDetailIsPlaceholder = false;
  });

  afterEach(() => vi.useRealTimers());

  it("shows last updated only after an exact completion event", () => {
    renderHeader();
    expect(screen.queryByText(/Last updated on/i)).not.toBeInTheDocument();

    act(() => {
      window.dispatchEvent(
        new CustomEvent("observe-aggregation-completed", {
          detail: {
            observeId: "project-1",
            queryCompletedAt: "2026-08-03T12:34:00",
          },
        }),
      );
    });

    expect(
      screen.getByText(/Last updated on 03\/08\/2026/i),
    ).toBeInTheDocument();
    expect(screen.getByText(/12:34 pm/i)).toBeInTheDocument();
  });

  it("scopes completion events to the current route and resets on navigation", () => {
    const view = render(
      <ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />,
    );

    act(() => {
      window.dispatchEvent(
        new CustomEvent("observe-aggregation-completed", {
          detail: {
            observeId: "project-2",
            queryCompletedAt: "2026-08-04T12:34:00Z",
          },
        }),
      );
    });
    expect(screen.queryByText(/Last updated on/i)).not.toBeInTheDocument();

    act(() => {
      window.dispatchEvent(
        new CustomEvent("observe-aggregation-completed", {
          detail: {
            observeId: "project-1",
            queryCompletedAt: "2026-08-03T12:34:00Z",
          },
        }),
      );
    });
    expect(screen.getByText(/Last updated on/i)).toBeInTheDocument();

    h.observeId = "project-2";
    h.pathname = "/dashboard/observe/project-2/llm-tracing";
    view.rerender(<ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />);
    expect(screen.queryByText(/Last updated on/i)).not.toBeInTheDocument();
  });

  it("uses explicit reload for aggregation and does not stamp request time", () => {
    const refreshData = renderHeader();
    const aggregationRefresh = vi.fn();
    window.addEventListener("observe-refresh", aggregationRefresh, {
      once: true,
    });

    fireEvent.click(
      screen.getByTestId("solar:refresh-linear").closest("button"),
    );

    expect(refreshData).toHaveBeenCalledWith({ includeAggregations: false });
    expect(aggregationRefresh).toHaveBeenCalledOnce();
    expect(screen.queryByText(/Last updated on/i)).not.toBeInTheDocument();
  });

  it("does not dispatch a duplicate refresh when the owner handled it", () => {
    const refreshData = renderHeader(vi.fn(() => true));
    const refresh = vi.fn();
    window.addEventListener("observe-refresh", refresh);

    fireEvent.click(
      screen.getByTestId("solar:refresh-linear").closest("button"),
    );

    expect(refreshData).toHaveBeenCalledWith({ includeAggregations: false });
    expect(refresh).not.toHaveBeenCalled();
    window.removeEventListener("observe-refresh", refresh);
  });

  it("dispatches the refresh when the owner refreshed rows in place", () => {
    renderHeader(vi.fn(() => false));
    const refresh = vi.fn();
    window.addEventListener("observe-refresh", refresh);

    fireEvent.click(
      screen.getByTestId("solar:refresh-linear").closest("button"),
    );

    expect(refresh).toHaveBeenCalledOnce();
    window.removeEventListener("observe-refresh", refresh);
  });

  it("refreshes rows in place after a project settings save", () => {
    const refreshData = renderHeader();
    const refresh = vi.fn();
    window.addEventListener("observe-refresh", refresh);

    h.configureProps.refreshGrid();

    expect(refreshData).toHaveBeenCalledWith({ inPlace: true });
    expect(refresh).not.toHaveBeenCalled();
    window.removeEventListener("observe-refresh", refresh);
  });

  const setAggregationRefreshing = (sourceId, refreshing) => {
    window.dispatchEvent(
      new CustomEvent("observe-aggregation-refresh-state", {
        detail: { observeId: "project-1", sourceId, refreshing },
      }),
    );
  };

  it("keeps grid reload available while exact aggregations refresh", () => {
    // A revisit's background revalidation must not lock the grids' Reload
    // for the whole exact read. While any aggregation refreshes, Reload
    // reloads rows only; the charts keep polling their own refresh.
    const refreshData = renderHeader();
    const aggregationRefresh = vi.fn();
    const listRefresh = vi.fn();
    window.addEventListener("observe-refresh", aggregationRefresh);
    window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, listRefresh);

    act(() => {
      setAggregationRefreshing("primary", true);
      setAggregationRefreshing("compare", true);
    });

    const rowsOnly = screen.getByRole("button", {
      name: "Reload rows (charts are refreshing)",
    });
    expect(rowsOnly).toBeEnabled();
    fireEvent.click(rowsOnly);
    expect(refreshData).toHaveBeenCalledWith({
      includeAggregations: false,
      listOnly: true,
    });
    expect(listRefresh).toHaveBeenCalledOnce();
    expect(aggregationRefresh).not.toHaveBeenCalled();

    act(() => setAggregationRefreshing("primary", false));
    expect(
      screen.getByRole("button", {
        name: "Reload rows (charts are refreshing)",
      }),
    ).toBeEnabled();

    act(() => setAggregationRefreshing("compare", false));
    const reload = screen.getByRole("button", { name: "Reload data" });
    expect(reload).toBeEnabled();
    fireEvent.click(reload);
    expect(aggregationRefresh).toHaveBeenCalledOnce();

    window.removeEventListener("observe-refresh", aggregationRefresh);
    window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, listRefresh);
  });

  it("keeps 10-second auto refresh scoped to list data", () => {
    vi.useFakeTimers();
    h.getStorage.mockReturnValue(true);
    const aggregationRefresh = vi.fn();
    const listRefresh = vi.fn();
    window.addEventListener("observe-refresh", aggregationRefresh, {
      once: true,
    });
    window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, listRefresh, {
      once: true,
    });
    const refreshData = renderHeader();

    act(() => vi.advanceTimersByTime(10_000));

    expect(refreshData).not.toHaveBeenCalled();
    expect(listRefresh).toHaveBeenCalledOnce();
    expect(aggregationRefresh).not.toHaveBeenCalled();
    expect(screen.queryByText(/Last updated on/i)).not.toBeInTheDocument();
  });

  it("skips auto refresh while hidden and refreshes once on visible", () => {
    vi.useFakeTimers();
    h.getStorage.mockReturnValue(true);
    const ownVisibility = Object.getOwnPropertyDescriptor(
      document,
      "visibilityState",
    );
    const setVisibilityState = (state) => {
      Object.defineProperty(document, "visibilityState", {
        configurable: true,
        value: state,
      });
    };
    const events = [];
    const listRefresh = (event) => events.push(event.detail);
    window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, listRefresh);

    try {
      setVisibilityState("hidden");
      const view = render(
        <ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />,
      );

      act(() => vi.advanceTimersByTime(30_000));
      expect(events).toHaveLength(0);

      setVisibilityState("visible");
      act(() => document.dispatchEvent(new Event("visibilitychange")));
      expect(events).toHaveLength(1);
      expect(events[0]).toEqual({ observeId: "project-1" });

      setVisibilityState("hidden");
      act(() => document.dispatchEvent(new Event("visibilitychange")));
      expect(events).toHaveLength(1);

      setVisibilityState("visible");
      act(() => document.dispatchEvent(new Event("visibilitychange")));
      expect(events).toHaveLength(2);

      act(() => vi.advanceTimersByTime(5_000));
      expect(events).toHaveLength(2);
      act(() => vi.advanceTimersByTime(5_000));
      expect(events).toHaveLength(3);

      view.unmount();
      act(() => document.dispatchEvent(new Event("visibilitychange")));
      act(() => vi.advanceTimersByTime(20_000));
      expect(events).toHaveLength(3);
    } finally {
      window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, listRefresh);
      if (ownVisibility) {
        Object.defineProperty(document, "visibilityState", ownVisibility);
      } else {
        delete document.visibilityState;
      }
    }
  });

  it("turns auto refresh off when an explicit paginator leaves page one", () => {
    vi.useFakeTimers();
    h.getStorage.mockReturnValue(true);
    const listRefresh = vi.fn();
    window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, listRefresh);
    renderHeader();

    act(() => {
      window.dispatchEvent(
        new CustomEvent(OBSERVE_PAGE_CHANGED_EVENT, { detail: { page: 2 } }),
      );
    });
    expect(h.setStorage).toHaveBeenCalledWith("autoRefresh", false);

    act(() => vi.advanceTimersByTime(10_000));
    expect(listRefresh).not.toHaveBeenCalled();
    window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, listRefresh);
  });

  it("keeps the page-change shutoff armed while auto refresh is off", () => {
    h.getStorage.mockReturnValue(false);
    renderHeader();

    act(() => {
      window.dispatchEvent(
        new CustomEvent(OBSERVE_PAGE_CHANGED_EVENT, { detail: { page: 2 } }),
      );
    });

    expect(h.setStorage).toHaveBeenCalledWith("autoRefresh", false);
  });

  it("refreshes page 1 passively when auto refresh polling is off", () => {
    vi.useFakeTimers();
    resetPassiveListRefreshThrottle();
    h.getStorage.mockReturnValue(false);
    const events = [];
    const listener = (event) => events.push(event.detail);
    window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, listener);

    renderHeader();

    // Does not fire at the 10s polling cadence while polling is off.
    act(() => vi.advanceTimersByTime(10_000));
    expect(events).toHaveLength(0);

    // Fires on the passive background cadence so newly ingested traces appear
    // without a manual reload or query change.
    act(() =>
      vi.advanceTimersByTime(PASSIVE_LIST_REFRESH_INTERVAL_MS - 10_000),
    );
    expect(events).toHaveLength(1);
    expect(events[0]).toMatchObject({
      observeId: "project-1",
      passive: true,
      reason: "interval",
    });

    window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, listener);
  });

  it("refreshes page 1 on tab focus when polling is off and suppresses on page > 1", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-18T03:00:00Z"));
    resetPassiveListRefreshThrottle();
    h.getStorage.mockReturnValue(false);
    const events = [];
    const listener = (event) => events.push(event.detail);
    window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, listener);

    renderHeader();

    act(() => window.dispatchEvent(new Event("focus")));
    expect(events).toHaveLength(1);
    expect(events[0]).toMatchObject({
      observeId: "project-1",
      passive: true,
      reason: "focus",
    });

    // Rapid repeat focus within throttle window is ignored.
    act(() => window.dispatchEvent(new Event("focus")));
    expect(events).toHaveLength(1);

    // After throttle window passes, focus refreshes again.
    act(() => vi.advanceTimersByTime(FOCUS_LIST_REFRESH_MIN_GAP_MS + 100));
    act(() => window.dispatchEvent(new Event("focus")));
    expect(events).toHaveLength(2);

    // Leaving page 1 suppresses passive refreshes.
    act(() => {
      window.dispatchEvent(
        new CustomEvent(OBSERVE_PAGE_CHANGED_EVENT, { detail: { page: 2 } }),
      );
    });
    act(() => vi.advanceTimersByTime(PASSIVE_LIST_REFRESH_INTERVAL_MS * 2));
    act(() => window.dispatchEvent(new Event("focus")));
    expect(events).toHaveLength(2);

    window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, listener);
  });

  it.each([
    [
      "unresolved project detail while loading",
      "/dashboard/observe/project-1/llm-tracing",
      undefined,
      {},
      false,
    ],
    [
      "placeholder detail from a previous non-simulator project",
      "/dashboard/observe/project-1/llm-tracing",
      { source: "traces" },
      {},
      true,
    ],
    [
      "simulator voice-calls project",
      "/dashboard/observe/project-1/llm-tracing",
      { source: "simulator" },
      {},
      false,
    ],
    [
      "users tab",
      "/dashboard/observe/project-1/users",
      { source: "traces" },
      {},
      false,
    ],
    [
      "sessions tab",
      "/dashboard/observe/project-1/sessions",
      { source: "traces" },
      {},
      false,
    ],
    [
      "spans tab",
      "/dashboard/observe/project-1/llm-tracing",
      { source: "traces" },
      { selectedTab: "spans" },
      false,
    ],
  ])(
    "suppresses passive refresh when polling is off on %s",
    (_label, pathname, projectDetail, extraProps, isPlaceholder = false) => {
      vi.useFakeTimers();
      vi.setSystemTime(new Date("2026-12-18T03:00:00Z"));
      resetPassiveListRefreshThrottle();
      h.getStorage.mockReturnValue(false);
      h.pathname = pathname;
      h.projectDetail = projectDetail;
      h.projectDetailIsPlaceholder = isPlaceholder;
      const events = [];
      const listener = (event) => events.push(event.detail);
      window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, listener);

      render(
        <ObserveHeader
          text="LLM Tracing"
          refreshData={vi.fn()}
          {...extraProps}
        />,
      );

      act(() => vi.advanceTimersByTime(PASSIVE_LIST_REFRESH_INTERVAL_MS * 2));
      act(() => window.dispatchEvent(new Event("focus")));
      act(() => document.dispatchEvent(new Event("visibilitychange")));
      expect(events).toHaveLength(0);

      window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, listener);
    },
  );

  it("never dispatches passive refreshes across cold load into a simulator voice project (OBS-E2E-008)", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-18T03:00:00Z"));
    resetPassiveListRefreshThrottle();
    h.getStorage.mockReturnValue(false);
    h.pathname = "/dashboard/observe/voice-proj-1/llm-tracing";
    h.observeId = "voice-proj-1";
    h.projectDetail = undefined;
    h.projectDetailIsPlaceholder = false;
    const events = [];
    const listener = (event) => events.push(event.detail);
    window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, listener);

    const { rerender } = render(
      <ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />,
    );

    // Cold entry before GET /tracer/project/{id}/ resolves.
    act(() => window.dispatchEvent(new Event("focus")));
    act(() => document.dispatchEvent(new Event("visibilitychange")));
    act(() => vi.advanceTimersByTime(PASSIVE_LIST_REFRESH_INTERVAL_MS));

    // Project detail resolves as simulator (voice calls).
    h.projectDetail = { source: "simulator" };
    rerender(<ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />);

    act(() => vi.advanceTimersByTime(PASSIVE_LIST_REFRESH_INTERVAL_MS * 3));
    act(() => window.dispatchEvent(new Event("focus")));
    act(() => document.dispatchEvent(new Event("visibilitychange")));

    expect(events).toHaveLength(0);
    window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, listener);
  });

  it("defers passive interval ticks while the user is actively interacting", () => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date("2026-12-18T03:00:00Z"));
    resetPassiveListRefreshThrottle();
    h.getStorage.mockReturnValue(false);
    const events = [];
    const listener = (event) => events.push(event.detail);
    window.addEventListener(OBSERVE_LIST_REFRESH_EVENT, listener);

    renderHeader();

    // User clicks/filters mid-window: the 30s tick must not clobber page 1.
    act(() => vi.advanceTimersByTime(PASSIVE_LIST_REFRESH_INTERVAL_MS - 5_000));
    act(() => window.dispatchEvent(new Event("pointerdown")));
    act(() => vi.advanceTimersByTime(5_000));
    expect(events).toHaveLength(0);

    // Once idle for a full passive interval, the next tick fires.
    act(() => vi.advanceTimersByTime(PASSIVE_LIST_REFRESH_INTERVAL_MS));
    expect(events).toHaveLength(1);
    expect(events[0]).toMatchObject({
      observeId: "project-1",
      passive: true,
      target: "trace",
      reason: "interval",
    });

    window.removeEventListener(OBSERVE_LIST_REFRESH_EVENT, listener);
  });

  it.each([
    [
      "LLM Tracing",
      "/dashboard/observe/project-1/llm-tracing",
      "/tracer/trace/get_trace_export_data/",
      {
        selectedTab: "trace",
        filterTrace: [
          {
            id: "ui-filter-1",
            column_id: "status",
            filter_config: {
              filter_type: "text",
              filter_op: "equals",
              filter_value: "ERROR",
            },
          },
        ],
      },
      [
        {
          column_id: "status",
          filter_config: {
            filter_type: "text",
            filter_op: "equals",
            filter_value: "ERROR",
          },
        },
      ],
    ],
    [
      "Sessions",
      "/dashboard/observe/project-1/sessions",
      "/tracer/trace-session/get_trace_session_export_data/",
      {
        filterSession: [
          {
            id: "ui-session-1",
            column_id: "session_name",
            filter_config: {
              filter_type: "text",
              filter_op: "contains",
              filter_value: "checkout",
            },
          },
        ],
      },
      [
        {
          column_id: "session_name",
          filter_config: {
            filter_type: "text",
            filter_op: "contains",
            filter_value: "checkout",
          },
        },
      ],
    ],
  ])(
    "exports a bounded CSV for %s honoring active local filters and disclosing row-limit truncation",
    async (text, pathname, expectedEndpoint, filterProps, expectedFilters) => {
      h.pathname = pathname;
      h.projectDetail = { source: "simulator" };
      axios.get.mockResolvedValueOnce({
        data: "id,name\n1,demo\n# truncated: narrow filters for remaining rows\n",
      });
      const createObjectURL = vi.fn(() => "blob:bounded-csv");
      const revokeObjectURL = vi.fn();
      const origCreate = URL.createObjectURL;
      const origRevoke = URL.revokeObjectURL;
      URL.createObjectURL = createObjectURL;
      URL.revokeObjectURL = revokeObjectURL;
      const clickSpy = vi
        .spyOn(HTMLAnchorElement.prototype, "click")
        .mockImplementation(() => {});

      try {
        render(
          <ObserveHeader text={text} refreshData={vi.fn()} {...filterProps} />,
        );

        const exportButton = screen.getByRole("button", {
          name: "Export CSV (bounded)",
        });
        expect(exportButton).toBeEnabled();

        fireEvent.click(exportButton);

        await waitFor(() =>
          expect(axios.get).toHaveBeenCalledWith(expectedEndpoint, {
            params: {
              project_id: "project-1",
              filters: JSON.stringify(expectedFilters),
            },
            responseType: "text",
          }),
        );
        expect(clickSpy).toHaveBeenCalledTimes(1);
        expect(revokeObjectURL).toHaveBeenCalledWith("blob:bounded-csv");
        expect(enqueueSnackbar).toHaveBeenCalledWith(
          "Exported bounded CSV (row limit reached; narrow filters for remaining rows)",
          { variant: "info" },
        );
      } finally {
        clickSpy.mockRestore();
        URL.createObjectURL = origCreate;
        URL.revokeObjectURL = origRevoke;
      }
    },
  );

  // The Trace page's toolbar exports every row; a voice project's has none.
  it.each([
    ["traces", 0],
    ["simulator", 1],
  ])("on the Trace page of a %s project offers %i export", (source, count) => {
    h.pathname = "/dashboard/observe/project-1/llm-tracing";
    h.projectDetail = { source };
    renderHeader();
    expect(
      screen.queryAllByRole("button", { name: "Export CSV (bounded)" }),
    ).toHaveLength(count);
  });

  it("exports the calls of a voice project also while Spans is pressed", async () => {
    // LLMTracingView keeps the call list open there, whatever the tab.
    h.pathname = "/dashboard/observe/project-1/llm-tracing";
    h.projectDetail = { id: "project-1", name: "Calls", source: "simulator" };
    const filterTrace = [
      {
        column_id: "status",
        filter_config: {
          filter_type: "text",
          filter_op: "equals",
          filter_value: "ERROR",
        },
      },
    ];
    axios.get.mockResolvedValueOnce({ data: "trace_id\nt1\n" });
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:calls");
    URL.revokeObjectURL = vi.fn();
    const names = [];
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(function click() {
        names.push(this.getAttribute("download"));
      });

    try {
      render(
        <ObserveHeader
          text="LLM Tracing"
          refreshData={vi.fn()}
          selectedTab="spans"
          filterTrace={filterTrace}
          filterSpan={[]}
        />,
      );
      fireEvent.click(
        screen.getByRole("button", { name: "Export CSV (bounded)" }),
      );
      await waitFor(() => expect(names).toEqual(["Calls_traces.csv"]));
      expect(axios.get).toHaveBeenCalledWith(
        "/tracer/trace/get_trace_export_data/",
        {
          params: {
            project_id: "project-1",
            filters: JSON.stringify(filterTrace),
          },
          responseType: "text",
        },
      );
    } finally {
      clickSpy.mockRestore();
      URL.createObjectURL = origCreate;
      URL.revokeObjectURL = origRevoke;
      h.projectDetail = { source: "traces" };
    }
  });

  it("falls back to URL primaryTraceFilter when local filter props are absent", async () => {
    h.projectDetail = { source: "simulator" };
    h.pathname = "/dashboard/observe/project-1/llm-tracing";
    const urlFilters = [
      {
        column_id: "status",
        filter_config: {
          filter_type: "text",
          filter_op: "equals",
          filter_value: "OK",
        },
      },
    ];
    window.history.replaceState(
      {},
      "",
      `/dashboard/observe/project-1/llm-tracing?primaryTraceFilter=${encodeURIComponent(JSON.stringify(urlFilters))}`,
    );
    axios.get.mockResolvedValueOnce({ data: "id,name\n1,demo\n" });
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:url-fallback");
    URL.revokeObjectURL = vi.fn();
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    try {
      render(<ObserveHeader text="LLM Tracing" refreshData={vi.fn()} />);
      fireEvent.click(
        screen.getByRole("button", { name: "Export CSV (bounded)" }),
      );
      await waitFor(() =>
        expect(axios.get).toHaveBeenCalledWith(
          "/tracer/trace/get_trace_export_data/",
          {
            params: {
              project_id: "project-1",
              filters: JSON.stringify(urlFilters),
            },
            responseType: "text",
          },
        ),
      );
      expect(enqueueSnackbar).toHaveBeenCalledWith(
        "Exported CSV (bounded to current export row limit)",
        { variant: "success" },
      );
    } finally {
      clickSpy.mockRestore();
      URL.createObjectURL = origCreate;
      URL.revokeObjectURL = origRevoke;
      window.history.replaceState({}, "", "/");
    }
  });

  it.each([
    [
      "Sessions",
      undefined,
      "/dashboard/observe/project-1/sessions",
      "/tracer/trace-session/get_trace_session_export_data/",
      true,
    ],
    [
      "LLM Tracing",
      "trace",
      "/dashboard/observe/project-1/llm-tracing",
      "/tracer/trace/get_trace_export_data/",
      true,
    ],
    [
      "LLM Tracing",
      "spans",
      "/dashboard/observe/project-1/llm-tracing",
      "/tracer/observation-span/get_spans_export_data/",
      false,
    ],
  ])(
    "the %s (%s) export sends the address's topic only where its list takes one",
    async (text, selectedTab, pathname, expectedEndpoint, sendsTopic) => {
      h.pathname = pathname;
      // On LLM Tracing the header offers this export for a voice project's calls
      // and for the Spans tab of any other project.
      h.projectDetail = {
        source: selectedTab === "spans" ? "traces" : "simulator",
      };
      window.history.replaceState(
        {},
        "",
        `${pathname}?topic=${encodeURIComponent("want:0b5c3a1e-7d2f-4c8a-9e61-3f2a1b0c9d8e")}`,
      );
      const topic = topicParamOf(window.location.search);
      expect(topic).toBeTruthy();
      axios.get.mockResolvedValueOnce({ data: "id\n1\n" });
      const origCreate = URL.createObjectURL;
      const origRevoke = URL.revokeObjectURL;
      URL.createObjectURL = vi.fn(() => "blob:topic");
      URL.revokeObjectURL = vi.fn();
      const clickSpy = vi
        .spyOn(HTMLAnchorElement.prototype, "click")
        .mockImplementation(() => {});

      try {
        render(
          <ObserveHeader
            text={text}
            selectedTab={selectedTab}
            refreshData={vi.fn()}
          />,
        );
        fireEvent.click(
          screen.getByRole("button", { name: "Export CSV (bounded)" }),
        );
        await waitFor(() =>
          expect(axios.get).toHaveBeenCalledWith(expectedEndpoint, {
            params: {
              project_id: "project-1",
              ...(sendsTopic && { topic }),
            },
            responseType: "text",
          }),
        );
      } finally {
        clickSpy.mockRestore();
        URL.createObjectURL = origCreate;
        URL.revokeObjectURL = origRevoke;
        window.history.replaceState({}, "", "/");
      }
    },
  );

  it("keeps the Users export control hidden", () => {
    h.pathname = "/dashboard/observe/project-1/users";
    render(<ObserveHeader text="Users" refreshData={vi.fn()} />);

    expect(
      screen.queryByRole("button", {
        name: "Export CSV (bounded)",
      }),
    ).not.toBeInTheDocument();
  });

  it("shows Agent: not linked · Link an agent in the header when the project has no linked agent", () => {
    h.projectDetail = {
      id: "project-1",
      name: "billing-prod",
      linked_agent: null,
    };
    renderHeader();

    expect(screen.getByText("Agent: not linked")).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Link an agent" }),
    ).toBeInTheDocument();
  });

  it("shows the linked agent link in the header when linked_agent is present", () => {
    h.projectDetail = {
      id: "project-1",
      name: "billing-prod",
      linked_agent: { id: "agent-42", name: "Billing Bot" },
    };
    renderHeader();

    expect(
      screen.getByRole("link", { name: /Agent:\s*Billing Bot/i }),
    ).toHaveAttribute("href", "/dashboard/agents/connected/agent-42");
  });

  it("exports spans from get_spans_export_data with span filters and _spans.csv filename on Spans tab", async () => {
    axios.get.mockResolvedValueOnce({ data: "span_id,name\ns-1,llm\n" });
    const origCreate = URL.createObjectURL;
    const origRevoke = URL.revokeObjectURL;
    URL.createObjectURL = vi.fn(() => "blob:spans");
    URL.revokeObjectURL = vi.fn();
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});
    const setAttrSpy = vi.spyOn(HTMLAnchorElement.prototype, "setAttribute");

    try {
      h.projectDetail = {
        id: "project-1",
        name: "billing-prod",
        source: "traces",
      };
      render(
        <ObserveHeader
          text="LLM Tracing"
          selectedTab="spans"
          filterSpan={[
            {
              column_id: "observation_type",
              filter_config: {
                filter_type: "text",
                filter_op: "equals",
                filter_value: "llm",
              },
            },
          ]}
          refreshData={vi.fn()}
        />,
      );

      fireEvent.click(
        screen.getByRole("button", { name: "Export CSV (bounded)" }),
      );

      await waitFor(() =>
        expect(axios.get).toHaveBeenCalledWith(
          "/tracer/observation-span/get_spans_export_data/",
          expect.objectContaining({
            responseType: "text",
            params: {
              project_id: "project-1",
              filters: JSON.stringify([
                {
                  column_id: "observation_type",
                  filter_config: {
                    filter_type: "text",
                    filter_op: "equals",
                    filter_value: "llm",
                  },
                },
              ]),
            },
          }),
        ),
      );
      expect(setAttrSpy).toHaveBeenCalledWith(
        "download",
        "billing-prod_spans.csv",
      );
    } finally {
      setAttrSpy.mockRestore();
      clickSpy.mockRestore();
      URL.createObjectURL = origCreate;
      URL.revokeObjectURL = origRevoke;
    }
  });

  describe("bounded CSV export scope from the header config", () => {
    const errorsFilter = {
      column_id: "status",
      filter_config: {
        filter_type: "text",
        filter_op: "equals",
        filter_value: "ERROR",
      },
    };
    const nonAnnotatedFilter = {
      column_id: "has_annotation",
      filter_config: {
        filter_type: "boolean",
        filter_op: "equals",
        filter_value: false,
      },
    };
    const hasEvalFilter = {
      column_id: "has_eval",
      filter_config: {
        filter_type: "boolean",
        filter_op: "equals",
        filter_value: true,
      },
    };
    const chipFilter = {
      column_id: "model",
      filter_config: {
        filter_type: "text",
        filter_op: "equals",
        filter_value: "gpt-4o",
      },
    };

    const exportWithHeaderConfig = async ({
      props = {},
      headerConfig,
      viewConfig = null,
    }) => {
      // On LLM Tracing the header offers this export for a voice project's calls
      // and for the Spans tab of any other project.
      h.projectDetail = {
        source: headerConfig.selectedTab === "spans" ? "traces" : "simulator",
      };
      axios.get.mockResolvedValueOnce({ data: "id\n1\n" });
      const origCreate = URL.createObjectURL;
      const origRevoke = URL.revokeObjectURL;
      URL.createObjectURL = vi.fn(() => "blob:header-scope");
      URL.revokeObjectURL = vi.fn();
      const clickSpy = vi
        .spyOn(HTMLAnchorElement.prototype, "click")
        .mockImplementation(() => {});
      try {
        render(
          <ObserveHeaderContext.Provider
            value={{
              headerConfig,
              setHeaderConfig: vi.fn(),
              activeViewConfig: null,
              setActiveViewConfig: vi.fn(),
              registerGetViewConfig: vi.fn(),
              getViewConfig: () => viewConfig,
              registerGetViewRevision: vi.fn(),
              getViewRevision: () => null,
            }}
          >
            <ObserveHeader
              text="LLM Tracing"
              refreshData={vi.fn()}
              {...props}
            />
          </ObserveHeaderContext.Provider>,
        );
        fireEvent.click(
          screen.getByRole("button", { name: "Export CSV (bounded)" }),
        );
        await waitFor(() => expect(enqueueSnackbar).toHaveBeenCalled());
        expect(axios.get).toHaveBeenCalledTimes(1);
        return axios.get.mock.calls[0];
      } finally {
        clickSpy.mockRestore();
        URL.createObjectURL = origCreate;
        URL.revokeObjectURL = origRevoke;
      }
    };

    it("sends the Display toggle filters from the header's trace scope", async () => {
      const toggleFilters = [hasEvalFilter, errorsFilter, nonAnnotatedFilter];
      const [endpoint, options] = await exportWithHeaderConfig({
        headerConfig: { selectedTab: "trace", filterTrace: toggleFilters },
      });

      expect(endpoint).toBe("/tracer/trace/get_trace_export_data/");
      expect(options).toEqual({
        params: {
          project_id: "project-1",
          filters: JSON.stringify(toggleFilters),
        },
        responseType: "text",
      });
    });

    it.each([
      [
        "the Spans tab",
        "LLM Tracing",
        "/dashboard/observe/project-1/llm-tracing",
        { selectedTab: "spans", filterSpan: [errorsFilter] },
        "/tracer/observation-span/get_spans_export_data/",
      ],
      [
        "Sessions",
        "Sessions",
        "/dashboard/observe/project-1/sessions",
        { filterSession: [errorsFilter] },
        "/tracer/trace-session/get_trace_session_export_data/",
      ],
    ])(
      "sends the header's list scope for %s",
      async (_label, text, pathname, headerConfig, expectedEndpoint) => {
        h.pathname = pathname;
        const [endpoint, options] = await exportWithHeaderConfig({
          props: { text },
          headerConfig,
        });

        expect(endpoint).toBe(expectedEndpoint);
        expect(options).toEqual({
          params: {
            project_id: "project-1",
            filters: JSON.stringify([errorsFilter]),
          },
          responseType: "text",
        });
      },
    );

    it("does not send a view's extra filter chip twice", async () => {
      const [, options] = await exportWithHeaderConfig({
        headerConfig: {
          selectedTab: "trace",
          filterTrace: [chipFilter, errorsFilter],
        },
        viewConfig: { filters: [], extra_filters: [chipFilter] },
      });

      expect(JSON.parse(options.params.filters)).toEqual([
        chipFilter,
        errorsFilter,
      ]);
    });
  });
});
