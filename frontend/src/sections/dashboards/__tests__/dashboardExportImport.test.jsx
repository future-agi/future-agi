import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import {
  render,
  screen,
  fireEvent,
  waitFor,
  within,
} from "src/utils/test-utils";
import { paths } from "src/routes/paths";
import { validateContractedRequestConfig } from "src/api/contracts/openapi-contract";
import {
  DASHBOARD_EXPORT_SCHEMA_VERSION,
  DASHBOARD_IMPORT_MAX_WIDGETS,
  buildDashboardExportFilename,
  downloadDashboardJson,
  extractDashboardImportErrorMessage,
  parseAndValidateDashboardImportJson,
} from "../dashboardExportImport";
import ImportDashboardDialog from "../ImportDashboardDialog";
import DashboardsListView from "../DashboardsListView";
import DashboardDetailView from "../DashboardDetailView";

const h = vi.hoisted(() => ({
  list: null,
  navigate: vi.fn(),
  enqueueSnackbar: vi.fn(),
  createDashboard: { mutateAsync: vi.fn(), isPending: false },
  deleteDashboard: { mutate: vi.fn(), isPending: false },
  exportDashboard: { mutateAsync: vi.fn(), isPending: false },
  importDashboard: { mutateAsync: vi.fn(), isPending: false },
  dashboardData: {
    id: "dash-1",
    name: "Latency Overview",
    description: "Core latency widgets",
    widgets: [{ id: "w-1", name: "P95 Latency", position: 0, width: 12 }],
  },
  canEdit: {
    canCreate: true,
    canUpdate: true,
    canDelete: true,
    isReadOnly: false,
  },
  role: "Admin",
}));

vi.mock("src/hooks/useDashboards", () => ({
  useDashboardList: () => h.list,
  useCreateDashboard: () => h.createDashboard,
  useDeleteDashboard: () => h.deleteDashboard,
  useExportDashboard: () => h.exportDashboard,
  useImportDashboard: () => h.importDashboard,
  useDashboardDetail: () => ({
    data: h.dashboardData,
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
  useUpdateDashboard: () => ({ mutate: vi.fn() }),
  useUpdateWidget: () => ({ mutate: vi.fn() }),
  useDeleteWidget: () => ({ mutate: vi.fn(), isPending: false }),
  useReorderWidgets: () => ({ mutate: vi.fn() }),
  useDuplicateWidget: () => ({ mutate: vi.fn() }),
  useCreateWidget: () => ({ mutate: vi.fn() }),
  useResolveDashboardWorkspace: () => ({
    data: null,
    isLoading: false,
    isError: false,
    error: null,
    refetch: vi.fn(),
  }),
}));

vi.mock("src/hooks/use_cross_workspace_recovery", () => ({
  useCrossWorkspaceRecovery: () => ({
    isResolving: false,
    isSwitching: false,
    resolveAttempted: false,
    resolveError: null,
    switchError: null,
    retryResolve: vi.fn(),
  }),
}));

vi.mock("react-router-dom", async (orig) => ({
  ...(await orig()),
  useNavigate: () => h.navigate,
  useParams: () => ({ dashboardId: "dash-1" }),
}));

vi.mock("../hooks/useCanEditDashboard", () => ({
  default: () => h.canEdit,
}));

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: h.role }),
}));

vi.mock("../WidgetChart", () => ({
  default: () => <div data-testid="widget-chart" />,
}));

vi.mock("src/sections/projects/SQLQuery/SQLQueryWidget", () => ({
  default: () => <div data-testid="sql-query-widget" />,
}));

vi.mock("src/components/snackbar", () => ({
  useSnackbar: () => ({ enqueueSnackbar: h.enqueueSnackbar }),
}));

vi.mock("src/components/share-dialog", () => ({
  ShareDialog: () => null,
}));

const VALID_EXPORT_PAYLOAD = {
  schema_version: DASHBOARD_EXPORT_SCHEMA_VERSION,
  exported_at: "2026-12-22T12:00:00Z",
  dashboard: {
    name: "Latency Overview",
    description: "Core latency widgets",
    widgets: [
      {
        name: "P95 Latency",
        description: "",
        position: 0,
        width: 12,
        height: 4,
        query_config: {},
        chart_config: { chart_type: "line" },
      },
    ],
  },
};

const ALPHA = {
  id: "dash-1",
  name: "Latency Overview",
  widget_count: 1,
  created_by: { name: "Alice Park", email: "alice@example.com" },
  created_at: "2026-11-01T10:00:00Z",
  updated_at: "2026-11-02T10:00:00Z",
};

const originalCreateObjectURL = URL.createObjectURL;
const originalRevokeObjectURL = URL.revokeObjectURL;

function stubObjectUrl(returnValue) {
  const createObjectURL = vi.fn(() => returnValue);
  const revokeObjectURL = vi.fn();
  URL.createObjectURL = createObjectURL;
  URL.revokeObjectURL = revokeObjectURL;
  return { createObjectURL, revokeObjectURL };
}

beforeEach(() => {
  vi.clearAllMocks();
  h.list = {
    data: [ALPHA],
    isLoading: false,
    isError: false,
    isFetching: false,
    refetch: vi.fn(),
  };
  h.canEdit = {
    canCreate: true,
    canUpdate: true,
    canDelete: true,
    isReadOnly: false,
  };
  h.exportDashboard = { mutateAsync: vi.fn(), isPending: false };
  h.importDashboard = { mutateAsync: vi.fn(), isPending: false };
});

afterEach(() => {
  if (originalCreateObjectURL === undefined) {
    delete URL.createObjectURL;
  } else {
    URL.createObjectURL = originalCreateObjectURL;
  }
  if (originalRevokeObjectURL === undefined) {
    delete URL.revokeObjectURL;
  } else {
    URL.revokeObjectURL = originalRevokeObjectURL;
  }
  vi.restoreAllMocks();
});

describe("dashboardExportImport helpers", () => {
  it("builds safe lowercase JSON filenames", () => {
    expect(buildDashboardExportFilename("Latency & Error Overview!")).toBe(
      "latency-error-overview.json",
    );
    expect(buildDashboardExportFilename("   ")).toBe("dashboard.json");
  });

  it("validates a well-formed versioned dashboard export payload", () => {
    const result = parseAndValidateDashboardImportJson(
      JSON.stringify(VALID_EXPORT_PAYLOAD),
    );
    expect(result.ok).toBe(true);
    expect(result.summary).toEqual({
      name: "Latency Overview",
      description: "Core latency widgets",
      widgetCount: 1,
      schemaVersion: 1,
    });
  });

  it("rejects empty, malformed, unsupported schema, missing name, and oversized widget payloads", () => {
    expect(parseAndValidateDashboardImportJson("").ok).toBe(false);
    expect(parseAndValidateDashboardImportJson("{bad json").error).toMatch(
      /Invalid JSON/i,
    );
    expect(parseAndValidateDashboardImportJson("[]").error).toMatch(
      /must be an object/i,
    );
    expect(
      parseAndValidateDashboardImportJson(
        JSON.stringify({ schema_version: 2, dashboard: { name: "X" } }),
      ).error,
    ).toMatch(/Unsupported or missing schema_version/i);
    expect(
      parseAndValidateDashboardImportJson(
        JSON.stringify({ schema_version: 1, dashboard: { name: "  " } }),
      ).error,
    ).toMatch(/non-empty dashboard\.name/i);

    const tooManyWidgets = Array.from(
      { length: DASHBOARD_IMPORT_MAX_WIDGETS + 1 },
      (_, i) => ({ name: `Widget ${i}` }),
    );
    expect(
      parseAndValidateDashboardImportJson(
        JSON.stringify({
          schema_version: 1,
          dashboard: { name: "Too Big", widgets: tooManyWidgets },
        }),
      ).error,
    ).toMatch(/at most 100 widgets/i);
  });

  it("lets the import contract accept the pixel heights and topics chart the app exports", () => {
    const importConfig = (widget) =>
      validateContractedRequestConfig({
        method: "post",
        url: "/tracer/dashboard/import/",
        data: {
          schema_version: 1,
          dashboard: { name: "Round trip", widgets: [widget] },
        },
      });

    for (const widget of [
      { name: "Line", height: 320, chart_config: { chart_type: "line" } },
      { name: "SQL", height: 380 },
      { name: "Topics", height: 5, chart_config: { chart_type: "topics" } },
    ]) {
      const result = importConfig(widget);
      expect(result.ok, result.error?.message).toBe(true);
      expect(result.skipped).not.toBe(true);
    }
    expect(importConfig({ name: "Too tall", height: 10001 }).ok).toBe(false);
  });

  it("extracts nested validation and message errors cleanly", () => {
    expect(
      extractDashboardImportErrorMessage({
        response: {
          data: {
            errors: { schema_version: ["Unsupported schema_version: 99."] },
          },
        },
      }),
    ).toBe("schema_version: Unsupported schema_version: 99.");
    expect(
      extractDashboardImportErrorMessage({
        response: { data: { message: "Forbidden workspace." } },
      }),
    ).toBe("Forbidden workspace.");
    expect(extractDashboardImportErrorMessage({})).toBe(
      "Failed to import dashboard.",
    );
  });

  it("triggers a JSON file download and revokes the object URL", () => {
    const { createObjectURL, revokeObjectURL } = stubObjectUrl(
      "blob:dashboard-test",
    );
    const clickSpy = vi
      .spyOn(HTMLAnchorElement.prototype, "click")
      .mockImplementation(() => {});

    const filename = downloadDashboardJson(VALID_EXPORT_PAYLOAD);

    expect(filename).toBe("latency-overview.json");
    expect(createObjectURL).toHaveBeenCalledTimes(1);
    expect(clickSpy).toHaveBeenCalledTimes(1);
    expect(revokeObjectURL).toHaveBeenCalledWith("blob:dashboard-test");
  });
});

describe("ImportDashboardDialog", () => {
  it("validates pasted JSON, shows preview summary, and calls onImport", async () => {
    const onImport = vi.fn().mockResolvedValue(undefined);
    const onClose = vi.fn();

    render(
      <ImportDashboardDialog open onClose={onClose} onImport={onImport} />,
    );

    const importBtn = screen.getByRole("button", { name: "Import Dashboard" });
    expect(importBtn).toBeDisabled();

    const textarea = screen.getByPlaceholderText(/schema_version/i);
    fireEvent.change(textarea, { target: { value: "{invalid" } });
    expect(screen.getByRole("alert")).toHaveTextContent(/Invalid JSON/i);
    expect(importBtn).toBeDisabled();

    fireEvent.change(textarea, {
      target: { value: JSON.stringify(VALID_EXPORT_PAYLOAD) },
    });

    expect(screen.getByText("Latency Overview")).toBeInTheDocument();
    expect(screen.getByText(/Schema v1 · 1 widget/i)).toBeInTheDocument();
    expect(importBtn).toBeEnabled();

    fireEvent.click(importBtn);
    await waitFor(() => {
      expect(onImport).toHaveBeenCalledWith(VALID_EXPORT_PAYLOAD);
      expect(onClose).toHaveBeenCalledTimes(1);
    });
  });

  it("displays server validation errors and keeps the dialog open", async () => {
    const onImport = vi.fn().mockRejectedValue({
      response: {
        data: {
          errors: { dashboard: { name: ["Dashboard name cannot be empty."] } },
        },
      },
    });
    const onClose = vi.fn();

    render(
      <ImportDashboardDialog open onClose={onClose} onImport={onImport} />,
    );

    const textarea = screen.getByPlaceholderText(/schema_version/i);
    fireEvent.change(textarea, {
      target: { value: JSON.stringify(VALID_EXPORT_PAYLOAD) },
    });
    fireEvent.click(screen.getByRole("button", { name: "Import Dashboard" }));

    await waitFor(() => {
      expect(screen.getByRole("alert")).toHaveTextContent(
        /Dashboard name cannot be empty/i,
      );
    });
    expect(onClose).not.toHaveBeenCalled();
  });

  it("populates JSON from an uploaded .json file", async () => {
    render(
      <ImportDashboardDialog open onClose={vi.fn()} onImport={vi.fn()} />,
    );

    const file = new File([JSON.stringify(VALID_EXPORT_PAYLOAD)], "dash.json", {
      type: "application/json",
    });
    file.text = vi.fn().mockResolvedValue(JSON.stringify(VALID_EXPORT_PAYLOAD));

    const input = screen.getByLabelText("Upload dashboard JSON file");
    fireEvent.change(input, { target: { files: [file] } });

    await waitFor(() => {
      expect(screen.getByText("dash.json")).toBeInTheDocument();
      expect(screen.getByText("Latency Overview")).toBeInTheDocument();
    });
  });

  it("renders preview widget counts for 0, 1, and 2 widgets without a stray space before s", () => {
    render(
      <ImportDashboardDialog open onClose={vi.fn()} onImport={vi.fn()} />,
    );

    const textarea = screen.getByPlaceholderText(/schema_version/i);
    const widget = VALID_EXPORT_PAYLOAD.dashboard.widgets[0];

    [
      [[], "Schema v1 · 0 widgets"],
      [[widget], "Schema v1 · 1 widget"],
      [[widget, { ...widget, name: "Error Rate" }], "Schema v1 · 2 widgets"],
    ].forEach(([widgets, expected]) => {
      fireEvent.change(textarea, {
        target: {
          value: JSON.stringify({
            ...VALID_EXPORT_PAYLOAD,
            dashboard: { ...VALID_EXPORT_PAYLOAD.dashboard, widgets },
          }),
        },
      });
      expect(screen.getByText(expected).textContent).toBe(expected);
      expect(screen.queryByText(/widget\s+s/i)).not.toBeInTheDocument();
    });
  });
});

describe("DashboardsListView — export & import JSON", () => {
  it("opens Import JSON dialog, imports dashboard, and navigates to the new dashboard", async () => {
    h.importDashboard.mutateAsync.mockResolvedValue({
      data: { result: { id: "dash-new-99" } },
    });

    render(<DashboardsListView />);

    fireEvent.click(screen.getByRole("button", { name: "Import JSON" }));
    const textarea = screen.getByPlaceholderText(/schema_version/i);
    fireEvent.change(textarea, {
      target: { value: JSON.stringify(VALID_EXPORT_PAYLOAD) },
    });
    fireEvent.click(screen.getByRole("button", { name: "Import Dashboard" }));

    await waitFor(() => {
      expect(h.importDashboard.mutateAsync).toHaveBeenCalledWith(
        VALID_EXPORT_PAYLOAD,
      );
      expect(h.navigate).toHaveBeenCalledWith(
        paths.dashboard.dashboards.detail("dash-new-99"),
      );
      expect(h.enqueueSnackbar).toHaveBeenCalledWith("Dashboard imported", {
        variant: "success",
      });
    });
  });

  it("disables Import JSON when the user lacks create permission", () => {
    h.canEdit = {
      canCreate: false,
      canUpdate: false,
      canDelete: false,
      isReadOnly: true,
    };

    render(<DashboardsListView />);

    expect(screen.getByRole("button", { name: "Import JSON" })).toBeDisabled();
  });

  it("exports a dashboard row as JSON without navigating into it", async () => {
    stubObjectUrl("blob:row-export");
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    h.exportDashboard.mutateAsync.mockResolvedValue({
      data: { result: VALID_EXPORT_PAYLOAD },
    });

    render(<DashboardsListView />);

    const row = screen.getByRole("button", {
      name: "Open dashboard Latency Overview",
    });
    fireEvent.click(
      within(row).getByRole("button", { name: "Export dashboard as JSON" }),
    );

    await waitFor(() => {
      expect(h.exportDashboard.mutateAsync).toHaveBeenCalledWith("dash-1");
      expect(h.enqueueSnackbar).toHaveBeenCalledWith(
        "Dashboard exported as JSON",
        { variant: "success" },
      );
    });
    expect(h.navigate).not.toHaveBeenCalled();
  });
});

describe("DashboardDetailView — export JSON", () => {
  it("exports the active dashboard as JSON for both writers and read-only viewers", async () => {
    stubObjectUrl("blob:detail-export");
    vi.spyOn(HTMLAnchorElement.prototype, "click").mockImplementation(() => {});
    h.exportDashboard.mutateAsync.mockResolvedValue({
      data: { result: VALID_EXPORT_PAYLOAD },
    });
    h.canEdit = {
      canCreate: false,
      canUpdate: false,
      canDelete: false,
      isReadOnly: true,
    };

    render(<DashboardDetailView />);

    fireEvent.click(
      screen.getByRole("button", { name: "Export dashboard as JSON" }),
    );

    await waitFor(() => {
      expect(h.exportDashboard.mutateAsync).toHaveBeenCalledWith("dash-1");
      expect(h.enqueueSnackbar).toHaveBeenCalledWith(
        "Dashboard exported as JSON",
        { variant: "success" },
      );
    });
  });

  it("shows an error snackbar when dashboard export fails", async () => {
    h.exportDashboard.mutateAsync.mockRejectedValue(new Error("network"));

    render(<DashboardDetailView />);

    fireEvent.click(
      screen.getByRole("button", { name: "Export dashboard as JSON" }),
    );

    await waitFor(() => {
      expect(h.enqueueSnackbar).toHaveBeenCalledWith(
        "Failed to export dashboard",
        { variant: "error" },
      );
    });
  });
});
