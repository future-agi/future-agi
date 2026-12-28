import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, render, screen, fireEvent } from "src/utils/test-utils";
import DashboardDetailView from "../DashboardDetailView";
import { DATE_PRESETS, DEFAULT_WIDGET_HEIGHT } from "../constants";

// Controlled stubs (hoisted so the vi.mock factory can see them). `widgets` is
// per-test controllable so we can drive both the empty and populated dashboard.
const h = vi.hoisted(() => ({
  deleteWidget: { mutate: vi.fn(), isPending: false },
  deleteDashboard: { mutate: vi.fn(), isPending: false },
  exportDashboard: { mutateAsync: vi.fn(), isPending: false },
  widgets: [{ id: "w-1", name: "Tokens", position: 0, width: 12 }],
  dashboardData: {
    id: "dash-1",
    name: "My Dash",
    widgets: undefined,
  }, // set to null to simulate 404
  widgetChartProps: null,
  shareDialogProps: null,
  dashboardId: "dash-1",
  navigate: vi.fn(),
  refetch: vi.fn(),
  // Permission state the useCanEditDashboard mock returns; per-test controllable
  // so we can drive both the writer and viewer (read-only) paths.
  canEdit: {
    canCreate: true,
    canUpdate: true,
    canDelete: true,
    isReadOnly: false,
  },
  role: "Admin",
}));

const WRITER = {
  canCreate: true,
  canUpdate: true,
  canDelete: true,
  isReadOnly: false,
};
const VIEWER = {
  canCreate: false,
  canUpdate: false,
  canDelete: false,
  isReadOnly: true,
};

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardDetail: () => ({
    data: h.dashboardData ? { ...h.dashboardData, widgets: h.widgets } : null,
    isLoading: false,
    isError: !h.dashboardData,
    error: h.dashboardData ? null : { statusCode: 404 },
    refetch: h.refetch,
  }),
  useUpdateDashboard: () => ({ mutate: vi.fn() }),
  useUpdateWidget: () => ({ mutate: vi.fn() }),
  useDeleteWidget: () => h.deleteWidget,
  useDeleteDashboard: () => h.deleteDashboard,
  useExportDashboard: () => h.exportDashboard,
  useReorderWidgets: () => ({ mutate: vi.fn() }),
  useDuplicateWidget: () => ({ mutate: vi.fn() }),
  useCreateWidget: () => ({ mutate: vi.fn() }),
}));

vi.mock("react-router-dom", async (orig) => ({
  ...(await orig()),
  useParams: () => ({ dashboardId: h.dashboardId }),
  useNavigate: () => h.navigate,
}));

vi.mock("../hooks/useCanEditDashboard", () => ({
  default: () => h.canEdit,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: h.role }),
}));

vi.mock("../WidgetChart", () => ({
  default: (props) => {
    h.widgetChartProps = props;
    return <div data-testid="widget-chart" />;
  },
}));

vi.mock("src/sections/projects/SQLQuery/SQLQueryWidget", () => ({
  default: () => <div data-testid="sql-query-widget" />,
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: vi.fn() }),
}));

vi.mock("src/components/share-dialog", () => ({
  ShareDialog: (props) => {
    h.shareDialogProps = props;
    return null;
  },
}));

const openWidgetDeleteDialog = () => {
  fireEvent.click(screen.getByRole("button", { name: /widget options/i }));
  // The widget menu item is labelled just "Delete" (dashboard's is "Delete Dashboard").
  fireEvent.click(screen.getByRole("menuitem", { name: "Delete" }));
};

beforeEach(() => {
  h.dashboardId = "dash-1";
  h.role = "Admin";
});

describe("DashboardDetailView — delete confirmation", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.canEdit = { ...WRITER };
    h.deleteWidget.isPending = false;
    h.deleteDashboard.isPending = false;
    h.widgets = [{ id: "w-1", name: "Tokens", position: 0, width: 12 }];
    h.dashboardData = {
      id: "dash-1",
      name: "My Dash",
    };
  });

  it("widget delete: opens the keyed dialog with the widget's name", () => {
    render(<DashboardDetailView />);
    openWidgetDeleteDialog();
    expect(
      screen.getByText(/Are you sure you want to delete "Tokens"/),
    ).toBeInTheDocument();
  });

  it("widget delete: confirms with the right id and closes on settle (not synchronously)", () => {
    render(<DashboardDetailView />);
    openWidgetDeleteDialog();
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(h.deleteWidget.mutate).toHaveBeenCalledWith(
      { dashboardId: "dash-1", widgetId: "w-1" },
      // close happens in onSettled — pins the reviewer's fix (reverting to a
      // synchronous setConfirmDelete(null) would drop this callback).
      expect.objectContaining({ onSettled: expect.any(Function) }),
    );
  });

  it("widget delete: Delete button is disabled while the mutation is pending", () => {
    h.deleteWidget.isPending = true;
    render(<DashboardDetailView />);
    openWidgetDeleteDialog();
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
  });

  it("dashboard delete: deletes the dashboard by id, closing on settle", () => {
    render(<DashboardDetailView />);
    fireEvent.click(screen.getByRole("button", { name: /dashboard options/i }));
    fireEvent.click(
      screen.getByRole("menuitem", { name: /delete dashboard/i }),
    );
    expect(
      screen.getByText(/Are you sure you want to delete "My Dash"/),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(h.deleteDashboard.mutate).toHaveBeenCalledWith(
      "dash-1",
      expect.objectContaining({ onSettled: expect.any(Function) }),
    );
    expect(h.deleteWidget.mutate).not.toHaveBeenCalled();
  });
});

describe("DashboardDetailView — time filter bar visibility", () => {
  // A chip label unique to the global time-filter bar, read from the real
  // preset source (not hand-authored) so the assertion tracks what renders.
  const presetLabel = DATE_PRESETS.find((p) => p.value === "30D").label;

  beforeEach(() => {
    vi.clearAllMocks();
    h.canEdit = { ...WRITER };
    h.dashboardData = {
      id: "dash-1",
      name: "My Dash",
    };
  });

  it("hides the time filter bar on an empty (0-widget) dashboard", () => {
    h.widgets = [];
    render(<DashboardDetailView />);
    // The empty-state CTA is what should greet the user instead...
    expect(screen.getByText(/no widgets yet/i)).toBeInTheDocument();
    // ...and the interactive-but-inert time filter is not in the DOM.
    expect(screen.queryByText(presetLabel)).not.toBeInTheDocument();
  });

  it("shows the time filter bar once the dashboard has a widget", () => {
    h.widgets = [{ id: "w-1", name: "Tokens", position: 0, width: 12 }];
    render(<DashboardDetailView />);
    expect(screen.getByText(presetLabel)).toBeInTheDocument();
    expect(screen.queryByText(/no widgets yet/i)).not.toBeInTheDocument();
  });

  it("shows two side-by-side cards on an empty dashboard and navigates to widget/new on Add custom chart", () => {
    h.widgets = [];
    render(<DashboardDetailView />);

    const customCard = screen.getByTestId("empty-dashboard-custom-chart-card");
    const templateCard = screen.getByTestId("empty-dashboard-template-card");
    expect(customCard).toHaveTextContent("Add custom chart");
    expect(templateCard).toHaveTextContent("Use a template");
    expect(templateCard).toHaveTextContent(/not available in this release/i);

    fireEvent.click(templateCard);
    expect(h.navigate).not.toHaveBeenCalled();

    fireEvent.click(customCard);
    expect(h.navigate).toHaveBeenCalledWith(
      "/dashboard/dashboards/dash-1/widget/new",
    );

    // Accessible role="button" named "Add widget" + keyboard activation
    h.navigate.mockClear();
    const addWidgetBtn = screen.getByRole("button", { name: /^add widget$/i });
    expect(addWidgetBtn).toBe(customCard);
    fireEvent.keyDown(addWidgetBtn, { key: "Enter" });
    expect(h.navigate).toHaveBeenCalledWith(
      "/dashboard/dashboards/dash-1/widget/new",
    );
  });

  it("disables Add custom chart navigation for read-only viewers", () => {
    h.widgets = [];
    h.canEdit = { ...VIEWER };
    render(<DashboardDetailView />);

    expect(
      screen.queryByRole("button", { name: /^add widget$/i }),
    ).not.toBeInTheDocument();
    fireEvent.click(screen.getByTestId("empty-dashboard-custom-chart-card"));
    expect(h.navigate).not.toHaveBeenCalled();
  });
});

describe("DashboardDetailView — exact aggregation refresh", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.canEdit = { ...WRITER };
    h.widgetChartProps = null;
    h.widgets = [
      {
        id: "w-1",
        name: "Tokens",
        position: 0,
        width: 12,
        query_config: { metrics: [{ name: "Tokens" }] },
      },
    ];
  });

  it("refreshes widgets on demand and shows the last exact completion time", () => {
    render(<DashboardDetailView />);

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(screen.getByRole("button", { name: "Refreshing" })).toBeDisabled();
    expect(h.widgetChartProps.refreshRequestId).toBe(1);

    act(() => {
      h.widgetChartProps.onQuerySettled({
        dashboardId: "dash-1",
        widgetId: "w-1",
        refreshRequestId: 1,
        manualRefresh: true,
        exact: true,
        updatedAt: new Date(2026, 7, 3, 12, 34),
      });
    });

    expect(screen.getByRole("button", { name: "Refresh" })).toBeEnabled();
    expect(
      screen.getByText("Last updated Aug 3, 2026, 12:34 PM"),
    ).toBeInTheDocument();
  });

  it("unlocks manual refresh without reporting completion when polling pauses", () => {
    render(<DashboardDetailView />);

    fireEvent.click(screen.getByRole("button", { name: "Refresh" }));
    expect(screen.getByRole("button", { name: "Refreshing" })).toBeDisabled();

    act(() => {
      h.widgetChartProps.onQuerySettled({
        dashboardId: "dash-1",
        widgetId: "w-1",
        refreshRequestId: 1,
        manualRefresh: true,
        exact: false,
        pollingPaused: true,
        updatedAt: null,
      });
    });

    expect(screen.getByRole("button", { name: "Refresh" })).toBeEnabled();
    expect(screen.queryByText(/Last updated/i)).not.toBeInTheDocument();
  });

  it("clears completion state on dashboard navigation and ignores stale callbacks", () => {
    const view = render(<DashboardDetailView />);
    const staleCallback = h.widgetChartProps.onQuerySettled;

    act(() => {
      staleCallback({
        dashboardId: "dash-1",
        widgetId: "w-1",
        refreshRequestId: 0,
        manualRefresh: false,
        exact: true,
        updatedAt: "2026-08-03T12:34:00Z",
      });
    });
    expect(screen.getByText(/Last updated/i)).toBeInTheDocument();

    h.dashboardId = "dash-2";
    view.rerender(<DashboardDetailView />);
    expect(screen.queryByText(/Last updated/i)).not.toBeInTheDocument();

    act(() => {
      staleCallback({
        dashboardId: "dash-1",
        widgetId: "w-1",
        refreshRequestId: 0,
        manualRefresh: false,
        exact: true,
        updatedAt: "2026-08-04T12:34:00Z",
      });
    });
    expect(screen.queryByText(/Last updated/i)).not.toBeInTheDocument();
  });
});

describe("DashboardDetailView — RBAC gating", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.widgets = [{ id: "w-1", name: "Tokens", position: 0, width: 12 }];
    h.dashboardData = {
      id: "dash-1",
      name: "My Dash",
    };
  });

  it("writer sees the write affordances", () => {
    h.canEdit = { ...WRITER };
    render(<DashboardDetailView />);
    expect(
      screen.getByRole("button", { name: /dashboard options/i }),
    ).toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /widget options/i }),
    ).toBeInTheDocument();
  });

  it("read-only viewer: every write affordance is gated out", () => {
    h.canEdit = { ...VIEWER };
    render(<DashboardDetailView />);
    // dashboard ⋮ menu (rename / add widget / delete dashboard) — trigger hidden
    expect(
      screen.queryByRole("button", { name: /dashboard options/i }),
    ).toBeNull();
    // per-widget ⋮ menu (edit / duplicate / resize / delete) — hidden
    expect(
      screen.queryByRole("button", { name: /widget options/i }),
    ).toBeNull();
    // add-widget affordance — hidden
    expect(screen.queryByRole("button", { name: /add widget/i })).toBeNull();
  });

  it("read-only viewer: the read path still renders (dashboard + widgets)", () => {
    h.canEdit = { ...VIEWER };
    render(<DashboardDetailView />);
    // chart still renders — viewers can view, just not edit
    expect(screen.getByTestId("widget-chart")).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Cross-workspace recovery behaviour
// ---------------------------------------------------------------------------

// Controlled stubs for the recovery hook so we can drive the resolve states.
const recovery = vi.hoisted(() => ({
  isResolving: false,
  isSwitching: false,
  resolveAttempted: false,
  resolveError: null,
  switchError: null,
  retryResolve: vi.fn(),
}));

vi.mock("src/hooks/use_cross_workspace_recovery", () => ({
  useCrossWorkspaceRecovery: () => ({
    isResolving: recovery.isResolving,
    isSwitching: recovery.isSwitching,
    resolveAttempted: recovery.resolveAttempted,
    resolveError: recovery.resolveError,
    switchError: recovery.switchError,
    retryResolve: recovery.retryResolve,
  }),
}));

describe("DashboardDetailView — cross-workspace recovery", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    recovery.isResolving = false;
    recovery.isSwitching = false;
    recovery.resolveError = null;
    recovery.switchError = null;
    h.widgets = [{ id: "w-1", name: "Tokens", position: 0, width: 12 }];
    // Simulate a 404 — the primary fetch failed, triggering the resolve path.
    h.dashboardData = null;
  });

  it("shows 'Looking for this dashboard…' when resolving", () => {
    recovery.isResolving = true;

    render(<DashboardDetailView />);
    expect(screen.getByText(/Looking for this dashboard/i)).toBeInTheDocument();
  });

  it("keeps showing the resolving state while the workspace switch is in flight", () => {
    // Between the resolve response and the hard reload there is a window
    // where neither fetch nor resolve is pending — the switch POST must keep
    // the loading state up so "not found" never flashes.
    recovery.isSwitching = true;

    render(<DashboardDetailView />);
    expect(screen.getByText(/Looking for this dashboard/i)).toBeInTheDocument();
  });

  it("shows 'Dashboard not found' when resolve also fails", () => {
    recovery.isResolving = false;
    recovery.resolveAttempted = true;

    render(<DashboardDetailView />);
    expect(
      screen.getByText(
        /Dashboard not found or you may not have access to this workspace/i,
      ),
    ).toBeInTheDocument();
  });

  it("shows the transient-failure retry UI when the resolve call itself fails non-404", () => {
    // The primary fetch 404'd (cross-workspace), but the resolve request hit
    // a network error / 5xx — that must not be presented as "not found".
    recovery.resolveAttempted = true;
    recovery.resolveError = { statusCode: 503 };

    render(<DashboardDetailView />);
    expect(
      screen.getByText(/Something went wrong while loading this dashboard/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
    expect(screen.queryByText(/Dashboard not found/i)).not.toBeInTheDocument();

    // Retry has to re-run both halves: the dashboard fetch and the workspace
    // lookup that failed. Without the second one the user stays stuck.
    fireEvent.click(screen.getByRole("button", { name: /retry/i }));
    expect(h.refetch).toHaveBeenCalledTimes(1);
    expect(recovery.retryResolve).toHaveBeenCalledTimes(1);
  });

  it("treats a failed workspace switch as transient and offers retry", () => {
    recovery.resolveAttempted = true;
    recovery.switchError = new Error("switch failed");

    render(<DashboardDetailView />);
    expect(
      screen.getByText(/Something went wrong while loading this dashboard/i),
    ).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /retry/i })).toBeInTheDocument();
    expect(screen.queryByText(/Dashboard not found/i)).not.toBeInTheDocument();
  });
});

describe("DashboardDetailView — widget description (TH-7678)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.canEdit = { ...WRITER };
    // Reset the 404 state the cross-workspace recovery suite leaves behind.
    h.dashboardData = { id: "dash-1", name: "My Dash" };
  });

  it("renders the description on the widget card", () => {
    h.widgets = [
      {
        id: "w-1",
        name: "Tokens",
        description: "Total tokens consumed per day",
        position: 0,
        width: 12,
      },
    ];
    render(<DashboardDetailView />);
    expect(screen.getByText("Tokens")).toBeInTheDocument();
    expect(
      screen.getByText("Total tokens consumed per day"),
    ).toBeInTheDocument();
  });

  it("renders the description for a read-only viewer too", () => {
    h.canEdit = { ...VIEWER };
    h.widgets = [
      {
        id: "w-1",
        name: "Tokens",
        description: "Total tokens consumed per day",
        position: 0,
        width: 12,
      },
    ];
    render(<DashboardDetailView />);
    expect(
      screen.getByText("Total tokens consumed per day"),
    ).toBeInTheDocument();
  });

  it("renders no description line when the widget has none", () => {
    h.widgets = [{ id: "w-1", name: "Tokens", position: 0, width: 12 }];
    const { container } = render(<DashboardDetailView />);
    // The card header holds the title row and nothing else.
    const header = container.querySelector(
      '[data-widget-id="w-1"] > div > div > div > div',
    );
    expect(header.children).toHaveLength(1);
  });

  it("treats a whitespace-only description as no description", () => {
    h.widgets = [
      {
        id: "w-1",
        name: "Tokens",
        description: "   ",
        position: 0,
        width: 12,
      },
    ];
    const { container } = render(<DashboardDetailView />);
    const header = container.querySelector(
      '[data-widget-id="w-1"] > div > div > div > div',
    );
    expect(header.children).toHaveLength(1);
  });
});

describe("DashboardDetailView — share", () => {
  const writeText = vi.fn().mockResolvedValue(undefined);
  const originalClipboard = Object.getOwnPropertyDescriptor(
    navigator,
    "clipboard",
  );

  beforeEach(() => {
    vi.clearAllMocks();
    h.canEdit = { ...WRITER };
    h.shareDialogProps = null;
    h.widgets = [{ id: "w-1", name: "Tokens", position: 0, width: 12 }];
    Object.defineProperty(navigator, "clipboard", {
      value: { writeText },
      configurable: true,
    });
  });

  afterEach(() => {
    if (originalClipboard) {
      Object.defineProperty(navigator, "clipboard", originalClipboard);
    } else {
      delete navigator.clipboard;
    }
  });

  it("Share button opens the share dialog for the current dashboard and leaves the clipboard alone", () => {
    render(<DashboardDetailView />);
    expect(h.shareDialogProps.open).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Share dashboard" }));

    expect(h.shareDialogProps).toMatchObject({
      open: true,
      resourceType: "dashboard",
      resourceId: "dash-1",
    });
    expect(writeText).not.toHaveBeenCalled();

    act(() => h.shareDialogProps.onClose());
    expect(h.shareDialogProps.open).toBe(false);
  });

  it("an open share dialog closes when another dashboard is opened", () => {
    const view = render(<DashboardDetailView />);
    fireEvent.click(screen.getByRole("button", { name: "Share dashboard" }));
    expect(h.shareDialogProps).toMatchObject({
      open: true,
      resourceId: "dash-1",
    });

    h.dashboardId = "dash-2";
    view.rerender(<DashboardDetailView />);

    expect(h.shareDialogProps).toMatchObject({
      open: false,
      resourceId: "dash-2",
    });
  });

  it("after a route change the dialog targets the newly opened dashboard", () => {
    const view = render(<DashboardDetailView />);
    h.dashboardId = "dash-2";
    view.rerender(<DashboardDetailView />);

    fireEvent.click(screen.getByRole("button", { name: "Share dashboard" }));

    expect(h.shareDialogProps).toMatchObject({
      open: true,
      resourceType: "dashboard",
      resourceId: "dash-2",
    });
    expect(writeText).not.toHaveBeenCalled();
  });

  it("read-only viewer can still open the share dialog", () => {
    h.canEdit = { ...VIEWER };
    render(<DashboardDetailView />);

    fireEvent.click(screen.getByRole("button", { name: "Share dashboard" }));

    expect(h.shareDialogProps).toMatchObject({
      open: true,
      resourceType: "dashboard",
      resourceId: "dash-1",
    });
    expect(writeText).not.toHaveBeenCalled();
  });
});

it("keeps a custom calendar day on apply / close / reopen without a phantom day", () => {
  h.canEdit = { ...WRITER };
  h.widgets = [{ id: "w-1", name: "Tokens", position: 0, width: 12 }];
  render(<DashboardDetailView />);
  fireEvent.click(screen.getByText("Custom", { exact: true }));
  for (const label of ["Start Date", "End Date"]) {
    fireEvent.change(screen.getByLabelText(label), {
      target: { value: "2026-11-01" },
    });
  }
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  const expected = {
    start: new Date(2026, 10, 1).toISOString(),
    end: new Date(2026, 10, 2).toISOString(),
  };
  expect(h.widgetChartProps.globalDateRange).toEqual(expected);
  fireEvent.click(screen.getByText("Nov 01 - Nov 01", { exact: true }));
  expect(screen.getByLabelText("Start Date")).toHaveValue("2026-11-01");
  expect(screen.getByLabelText("End Date")).toHaveValue("2026-11-01");
  expect(screen.getByRole("button", { name: "Done" })).toBeEnabled();
  fireEvent.click(screen.getByRole("button", { name: "Done" }));
  expect(h.widgetChartProps.globalDateRange).toEqual(expected);
});

describe("DashboardDetailView — widget card height fills down to the chart", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    h.canEdit = { ...WRITER };
    h.widgets = [{ id: "w-1", name: "Tokens", position: 0, width: 12 }];
  });

  it("makes every box from the fixed-height card down to the chart a flex fill", () => {
    const { container } = render(<DashboardDetailView />);
    const card = container.querySelector('[data-widget-id="w-1"] > div');
    const chartBox = screen.getByTestId("widget-chart").parentElement;
    expect(card).toContainElement(chartBox);

    expect(card).toHaveStyle({
      height: `${DEFAULT_WIDGET_HEIGHT}px`,
      display: "flex",
      flexDirection: "column",
    });

    const between = [];
    for (let node = chartBox; node !== card; node = node.parentElement) {
      between.unshift(node);
    }
    expect(between.length).toBeGreaterThanOrEqual(2);
    for (const node of between) {
      expect(node).toHaveStyle({ flexGrow: "1", minHeight: "0" });
    }
    for (const node of between.slice(0, -1)) {
      expect(node).toHaveStyle({ display: "flex", flexDirection: "column" });
    }
  });
});

describe("DashboardDetailView — create alert from widget", () => {
  const latencyWidget = {
    id: "w-lat",
    name: "Latency",
    position: 0,
    width: 12,
    query_config: {
      project_ids: ["proj-7"],
      metrics: [{ id: "latency", type: "system_metric", aggregation: "avg" }],
      filters: [
        {
          column_id: "observation_type",
          filter_config: {
            filter_type: "text",
            filter_op: "equals",
            filter_value: "llm",
          },
        },
      ],
    },
  };

  beforeEach(() => {
    vi.clearAllMocks();
    h.canEdit = { ...WRITER };
    h.role = "Admin";
    h.widgets = [latencyWidget];
    h.dashboardData = { id: "dash-1", name: "My Dash" };
  });

  it("navigates to pre-filled alert creation from the widget card header button", () => {
    render(<DashboardDetailView />);
    fireEvent.click(screen.getByRole("button", { name: "Create alert" }));

    expect(h.navigate).toHaveBeenCalledTimes(1);
    const targetUrl = h.navigate.mock.calls[0][0];
    const parsed = new URL(targetUrl, "https://app.example.com");
    expect(parsed.pathname).toBe("/dashboard/alerts");
    expect(parsed.searchParams.get("create")).toBe("1");
    expect(parsed.searchParams.get("metric_type")).toBe("span_response_time");
    expect(parsed.searchParams.get("project")).toBe("proj-7");
    expect(parsed.searchParams.get("name")).toBe("Latency alert");
    expect(JSON.parse(parsed.searchParams.get("filters"))).toEqual({
      observation_type: ["llm"],
    });
  });

  it("navigates to pre-filled alert creation from the widget options menu", () => {
    render(<DashboardDetailView />);
    fireEvent.click(screen.getByRole("button", { name: /widget options/i }));
    fireEvent.click(screen.getByRole("menuitem", { name: "Create alert" }));

    expect(h.navigate).toHaveBeenCalledTimes(1);
    const targetUrl = h.navigate.mock.calls[0][0];
    expect(targetUrl).toContain("/dashboard/alerts?create=1");
    expect(targetUrl).toContain("metric_type=span_response_time");
    expect(targetUrl).toContain("project=proj-7");
  });

  it("hides Create alert for SQL widgets", () => {
    h.widgets = [
      {
        id: "w-sql",
        name: "Custom SQL",
        position: 0,
        width: 12,
        query_config: {
          source: "sql",
          project_id: "proj-7",
          saved_query_id: "sq-1",
        },
      },
    ];
    render(<DashboardDetailView />);
    expect(
      screen.queryByRole("button", { name: "Create alert" }),
    ).not.toBeInTheDocument();
  });

  it("hides Create alert when the user lacks ADD_TASKS_ALERTS permission (viewer)", () => {
    h.canEdit = { ...VIEWER };
    h.role = "Viewer";
    render(<DashboardDetailView />);
    expect(
      screen.queryByRole("button", { name: "Create alert" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: /widget options/i }),
    ).toBeNull();
  });
});
