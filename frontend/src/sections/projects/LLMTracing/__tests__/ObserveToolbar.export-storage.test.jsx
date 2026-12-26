import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import userEvent from "@testing-library/user-event";
import { renderWithRouter, screen, waitFor } from "src/utils/test-utils";
import ObserveToolbar from "../ObserveToolbar";

// An installation whose file storage cannot keep an export private says so in
// GET /api/capabilities/. The export menu then gives that reason instead of
// buttons that cannot work; schedules, which write to the customer's own
// destination, stay open.
const { post, get } = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));
vi.mock("src/sections/settings/integrations/access", async (original) => ({
  ...(await original()),
  useCanManageIntegrations: () => true,
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { post, get },
}));
vi.mock("../TraceFilterPanel", () => ({ default: () => null }));
vi.mock("../BulkActionsBar", () => ({ default: () => null }));
vi.mock("src/components/custom-datepicker/DatePicker", () => ({
  default: () => null,
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("../tabStore", () => ({
  useTabStoreShallow: (selector) => selector({ openCreateModal: vi.fn() }),
}));

const REFUSAL =
  "This installation cannot store private export files. Exports need a private storage bucket (PRIVATE_STORAGE_BUCKET) that is separate from the upload bucket.";

// The body of futureagi/tfc/capabilities/views.py, with the service entry the
// view adds for exports. `reason` is present only when it is off.
const capabilities = (features) => ({
  data: {
    run_limits: { max_executions_per_run: 100 },
    deployment_flavor: "cloud_image",
    display_mode: "cloud",
    license_state: "not_applicable",
    features,
    metrics_enabled: false,
    coding_agent_attempts_enabled: false,
    voice_provider_import_enabled: false,
  },
});
const entry = {
  kind: "service",
  display_name: "Observe exports",
  allowed: true,
  reason_code: null,
  requires_network: false,
  oss_baseline: true,
};
const available = { observe_exports: entry };
const unavailable = {
  observe_exports: {
    ...entry,
    allowed: false,
    reason_code: "SERVICE_UNAVAILABLE",
    reason: REFUSAL,
  },
};

async function openExportMenu() {
  const user = userEvent.setup();
  renderWithRouter(
    <Routes>
      <Route
        path="/dashboard/observe/:observeId/*"
        element={
          <ObserveToolbar
            inline
            mode="traces"
            dateLabel="Past 7D"
            dateFilter={{ dateOption: "7D" }}
            columns={[]}
            cellHeight="Short"
            viewMode="graph"
            selectedCount={0}
            isFilterOpen={false}
            bulkExport={{
              projectId: "project-1",
              rowType: "traces",
              filters: [],
              attributeKeys: [],
              bookmarkedOnly: false,
            }}
          />
        }
      />
    </Routes>,
    { route: "/dashboard/observe/project-1/llm-tracing" },
  );
  await waitFor(() => expect(get).toHaveBeenCalledWith("/api/capabilities/"));
  await user.click(screen.getByRole("button", { name: "Export" }));
  return user;
}

beforeEach(() => {
  post.mockReset();
  get.mockReset();
});

afterEach(() => {
  window.history.replaceState({}, "", "/");
});

describe("the export menu and the installation's file storage", () => {
  it("gives the reason instead of an export that cannot be stored", async () => {
    get.mockResolvedValue(capabilities(unavailable));
    await openExportMenu();

    expect(await screen.findByText(REFUSAL)).toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Export all rows" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("button", { name: "Export options" }),
    ).not.toBeInTheDocument();
    expect(
      screen.queryByRole("combobox", { name: "Export format" }),
    ).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: "Schedule export" }),
    ).toBeEnabled();
    expect(
      screen.getByRole("button", { name: "Manage schedules" }),
    ).toBeEnabled();
    expect(post).not.toHaveBeenCalled();
  });

  it.each([
    ["the storage can keep it private", available],
    ["the server does not answer for exports", {}],
  ])("offers the export when %s", async (_case, features) => {
    get.mockResolvedValue(capabilities(features));
    // Never settles: only the request itself matters here.
    post.mockReturnValue(new Promise(() => {}));
    const user = await openExportMenu();

    expect(
      await screen.findByRole("button", { name: "Export options" }),
    ).toBeEnabled();
    await user.click(screen.getByRole("button", { name: "Export all rows" }));
    expect(post).toHaveBeenCalledWith("/tracer/bulk-exports/", {
      project_id: "project-1",
      row_type: "traces",
      filters: { filters: [], attribute_keys: [] },
      format: "csv",
    });
    expect(screen.queryByText(REFUSAL)).not.toBeInTheDocument();
  });

  it("shows the server's reason on the first click when the answer was not read", async () => {
    get.mockRejectedValue({ statusCode: 503 });
    // The 400 body of futureagi/tracer/views/bulk_export.py, spread onto the
    // error with its status by the axios interceptor.
    post.mockRejectedValueOnce({
      status: false,
      type: "validation_error",
      code: "export_storage_unavailable",
      detail: REFUSAL,
      message: REFUSAL,
      error: REFUSAL,
      result: REFUSAL,
      statusCode: 400,
    });
    const user = await openExportMenu();

    await user.click(
      await screen.findByRole("button", { name: "Export all rows" }),
    );
    expect(
      await screen.findByText(`Export could not be queued: ${REFUSAL}`),
    ).toBeInTheDocument();
  });
});
