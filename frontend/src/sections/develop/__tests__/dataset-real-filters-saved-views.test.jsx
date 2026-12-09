// @vitest-environment jsdom
// E724-3 + E724-4: Real server-backed dataset list filters, group-by, and
// saved views with caps.real = true. Keeps DevelopView, realBackendCaps,
// useDatasetListQuery, DatasetListControls, ViewMenu and useSavedViews real;
// only HTTP and unrelated heavy panels are stubbed.
import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
  within,
} from "src/utils/test-utils";
import { endpoints } from "src/utils/axios";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { useLayoutStore } from "src/sections/common/ux/oneview/layoutPrefs";
import DevelopView from "../DevelopView";
import { datasetCaps, setRealBackendForTests } from "../realBackendCaps";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  write: vi.fn(),
  toastCalls: [],
  toast: vi.fn((message, opts) => {
    h.toastCalls.push({ message, opts });
    return { undone: Promise.resolve(false) };
  }),
  noop: () => {},
  Null: () => null,
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      get: (...args) => h.get(...args),
      post: (...args) => h.write(...args),
      put: (...args) => h.write(...args),
      patch: (...args) => h.write(...args),
      delete: (...args) => h.write(...args),
    },
  };
});
vi.mock("src/sections/common/ux/toast", async (importOriginal) => ({
  ...(await importOriginal()),
  notify: (...args) => h.toast(...args),
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({
    role: "Owner",
    user: { id: "user-1", name: "Maya Chen" },
  }),
}));
vi.mock("src/contexts/OrganizationContext", async (importOriginal) => ({
  ...(await importOriginal()),
  useOrganization: () => ({ currentOrganizationId: "org-real-1" }),
}));
vi.mock("src/contexts/WorkspaceContext", async (importOriginal) => ({
  ...(await importOriginal()),
  useWorkspace: () => ({ currentWorkspaceId: "ws-real-1" }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: h.noop,
  handleOnDocsClicked: h.noop,
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/iconify", () => ({ default: h.Null }));
vi.mock("src/components/svg-color", () => ({ default: h.Null }));
vi.mock("../organize/realFolderApi", () => ({
  useRealFolderInventory: () => ({
    data: {
      folders: [{ id: "f-support", path: "support", count: 1, total: 1 }],
      all_count: 2,
      starred_count: 1,
    },
    isError: false,
    refetch: h.noop,
  }),
}));
vi.mock("../hooks/useDatasetStars", () => ({ default: h.noop }));
vi.mock("../organize/useDatasetOrganize", () => ({
  default: () => ({ openFor: h.noop }),
}));
vi.mock("../organize/useFolderActions", () => ({
  default: () => ({ open: h.noop }),
}));
vi.mock("../organize/FolderRail", () => ({
  default: () => <nav data-testid="folder-rail" aria-label="Folders" />,
}));
vi.mock("src/sections/common/ux/useShortcuts", () => ({
  default: h.noop,
  openShortcutSheet: h.noop,
}));
vi.mock("src/sections/develop-detail/Common/ConfigureDatasetModal", () => ({
  default: h.Null,
}));
vi.mock("src/sections/develop-detail/BaseColumnsDrawer", () => ({
  default: h.Null,
}));
vi.mock("src/sections/common/export/ExportDialog", () => ({
  DatasetExportDialog: h.Null,
}));
vi.mock("../DuplicateDataset/DuplicateDataset", () => ({ default: h.Null }));
vi.mock("../organize/DatasetSettingsDialog", () => ({ default: h.Null }));

/* eslint-disable react/prop-types */
vi.mock("src/components/data-table", () => ({
  DataTable: ({ data, groups, emptyContent }) => (
    <div data-testid="datasets-table">
      {Array.isArray(groups) && groups.length > 0 ? (
        groups.map((g) => (
          <div key={g.key || "empty"} data-testid={`group-${g.key || "empty"}`}>
            <span>{g.label}</span>
            {(g.rows ?? []).map((row) => (
              <div key={row.id} data-testid={`row-${row.id}`}>
                {row.name}
              </div>
            ))}
          </div>
        ))
      ) : data.length ? (
        data.map((row) => (
          <div key={row.id} data-testid={`row-${row.id}`}>
            {row.name}
          </div>
        ))
      ) : (
        emptyContent
      )}
    </div>
  ),
  DataTablePagination: () => null,
}));
/* eslint-enable react/prop-types */

const ROW_GOLDEN = {
  id: "11111111-1111-4111-8111-111111111111",
  name: "Golden refunds",
  tags: ["golden"],
  folder: "support",
  owner: "Maya Chen",
  kind: "rows",
  source: "build",
  starred: true,
  number_of_datapoints: 12,
  number_of_experiments: 2,
  number_of_optimisations: 0,
  derived_datasets: 0,
  created_at: "2026-11-11 10:00",
  updated_at: "2026-11-12 10:00",
};

const ROW_TRIAGE = {
  id: "22222222-2222-4222-8222-222222222222",
  name: "Billing triage",
  tags: ["triage"],
  folder: "finance",
  owner: "Asha Rao",
  kind: "rows",
  source: "upload",
  starred: false,
  number_of_datapoints: 5,
  number_of_experiments: 0,
  number_of_optimisations: 0,
  derived_datasets: 0,
  created_at: "2026-11-10 10:00",
  updated_at: "2026-11-10 12:00",
};

const ALL_ROWS = [ROW_GOLDEN, ROW_TRIAGE];
const BASE_FACETS = {
  tag: [
    { value: "golden", label: "golden", count: 1 },
    { value: "triage", label: "triage", count: 1 },
  ],
  folder: [
    { value: "support", label: "support", count: 1 },
    { value: "finance", label: "finance", count: 1 },
  ],
  owner: [
    { value: "Maya Chen", label: "Maya Chen", count: 1 },
    { value: "Asha Rao", label: "Asha Rao", count: 1 },
  ],
  kind: [{ value: "rows", label: "Rows", count: 2 }],
};

const GOLDEN_TAG_FILTER = JSON.stringify([
  {
    column_id: "tag",
    filter_config: {
      filter_type: "categorical",
      filter_op: "in",
      filter_value: ["golden"],
    },
  },
]);

function mockDatasetsQuery(params = {}) {
  let rows = [...ALL_ROWS];
  if (params.filters) {
    const parsed = JSON.parse(params.filters);
    for (const cond of parsed) {
      if (cond.column_id === "tag") {
        const vals = cond.filter_config?.filter_value ?? [];
        rows = rows.filter((r) => r.tags.some((t) => vals.includes(t)));
      }
      if (cond.column_id === "owner") {
        const vals = Array.isArray(cond.filter_config?.filter_value)
          ? cond.filter_config.filter_value
          : [cond.filter_config?.filter_value];
        rows = rows.filter((r) => vals.includes(r.owner));
      }
    }
  }
  let groups = null;
  if (params.group_by === "folder") {
    const byFolder = new Map();
    for (const r of rows) {
      const key = r.folder || "";
      if (!byFolder.has(key)) byFolder.set(key, []);
      byFolder.get(key).push(r);
    }
    groups = [...byFolder.entries()].map(([key, list]) => ({
      key,
      label: key || "No folder",
      count: list.length,
      below_baseline: 0,
      datasets: list,
    }));
  }
  return {
    data: {
      status: true,
      result: {
        datasets: rows,
        total_count: rows.length,
        total_pages: rows.length ? 1 : 0,
        groups,
        folders: [
          { path: "support", count: 1, total: 1 },
          { path: "finance", count: 1, total: 1 },
        ],
        facets: BASE_FACETS,
        metadata_types: {},
        left_out: {},
      },
    },
  };
}

let client;
const mount = (route = "/dashboard/develop") =>
  renderWithRouter(
    <QueryClientProvider client={client}>
      <DevelopView />
    </QueryClientProvider>,
    { route },
  );

const queryCalls = () =>
  h.get.mock.calls.filter(([url]) => url === endpoints.develop.w9.datasetsQuery);

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  useLayoutStore.setState({ byKey: {} });
  h.toastCalls.length = 0;
  h.toast.mockClear();
  h.write.mockReset().mockImplementation((url) => {
    throw new Error(`Unexpected write: ${url}`);
  });
  setLaunchOverrideForTest({ launch: true });
  setRealBackendForTests(true);
  h.get.mockReset().mockImplementation((url, { params } = {}) => {
    if (url === "/api/capabilities/") {
      return Promise.resolve({
        data: { features: { dataset_stars: { allowed: true } } },
      });
    }
    if (url === endpoints.develop.w9.datasetsQuery) {
      return Promise.resolve(mockDatasetsQuery(params));
    }
    if (url === endpoints.develop.getDatasets()) {
      return Promise.resolve({
        data: {
          status: true,
          result: {
            datasets: ALL_ROWS,
            total_count: ALL_ROWS.length,
            total_pages: 1,
          },
        },
      });
    }
    throw new Error(`Unexpected GET: ${url}`);
  });
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: 0 },
      mutations: { retry: false },
    },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
  setLaunchOverrideForTest(null);
  setRealBackendForTests(null);
  useLayoutStore.setState({ byKey: {} });
});

describe("E724-3 real server-backed dataset list filters, group-by & saved views", () => {
  it("routes real-backend list queries with filters & group-by through /model-hub/datasets/query/", async () => {
    expect(datasetCaps()).toMatchObject({
      real: true,
      listQuery: "w9-query",
      listFilters: true,
      listGroupBy: true,
      listSavedViews: true,
    });

    mount(
      `/dashboard/develop?f=${encodeURIComponent(GOLDEN_TAG_FILTER)}&group=folder`,
    );

    expect(await screen.findByText("Golden refunds")).toBeVisible();
    expect(screen.queryByText("Billing triage")).toBeNull();
    expect(screen.getByTestId("group-support")).toBeVisible();
    expect(
      screen.getByRole("button", { name: "Group by: Folder" }),
    ).toBeVisible();
    expect(screen.getByTestId("filter-chip")).toHaveTextContent(/golden/i);

    const calls = queryCalls();
    expect(calls.length).toBeGreaterThan(0);
    expect(calls.some(([, cfg]) => cfg?.params?.filters === GOLDEN_TAG_FILTER && cfg?.params?.group_by === "folder")).toBe(true);
  });

  it("changes group-by interactively on the real backend and queries /model-hub/datasets/query/", async () => {
    mount("/dashboard/develop");

    expect(await screen.findByText("Golden refunds")).toBeVisible();
    expect(screen.getByText("Billing triage")).toBeVisible();

    fireEvent.click(screen.getByRole("button", { name: "Group by: None" }));
    const folderOption = screen.getByRole("menuitemradio", { name: "Folder" });
    expect(folderOption).not.toHaveAttribute("aria-disabled", "true");
    fireEvent.click(folderOption);

    await waitFor(() =>
      expect(screen.getByTestId("group-support")).toBeVisible(),
    );
    expect(screen.getByTestId("group-finance")).toBeVisible();
    expect(
      queryCalls().some(([, cfg]) => cfg?.params?.group_by === "folder"),
    ).toBe(true);
  });

  it("saves, applies, deletes (with focus preservation), and restores a dataset list saved view on real backend", async () => {
    mount(
      `/dashboard/develop?f=${encodeURIComponent(GOLDEN_TAG_FILTER)}&group=folder`,
    );

    expect(await screen.findByText("Golden refunds")).toBeVisible();
    expect(screen.queryByText("Billing triage")).toBeNull();

    // Open View options -> Save as…
    fireEvent.click(screen.getByRole("button", { name: "View options" }));
    const viewDialog = within(
      screen.getByRole("dialog", { name: "View options" }),
    );
    const saveAsBtn = viewDialog.getByRole("button", { name: "Save as…" });
    expect(saveAsBtn).toBeEnabled();
    fireEvent.click(saveAsBtn);

    const saveDialog = within(
      await screen.findByRole("dialog", { name: "Save this view" }),
    );
    fireEvent.change(saveDialog.getByRole("textbox"), {
      target: { value: "Golden by folder" },
    });
    fireEvent.click(saveDialog.getByRole("button", { name: "Save view" }));
    await waitFor(() =>
      expect(
        screen.queryByRole("dialog", { name: "Save this view" }),
      ).toBeNull(),
    );

    // Reset view so both rows reappear and filter/group clear
    fireEvent.click(screen.getByRole("button", { name: "View options" }));
    const resetDialog = within(
      screen.getByRole("dialog", { name: "View options" }),
    );
    fireEvent.click(resetDialog.getByRole("button", { name: "Reset view" }));

    expect(await screen.findByText("Billing triage")).toBeVisible();
    expect(screen.getByText("Golden refunds")).toBeVisible();

    const callsBeforeApply = queryCalls().length;

    // Apply the saved view -> must query /model-hub/datasets/query/ with saved f & group
    fireEvent.click(screen.getByRole("button", { name: "View options" }));
    const applyDialog = within(
      screen.getByRole("dialog", { name: "View options" }),
    );
    fireEvent.click(
      applyDialog.getByRole("button", { name: "Golden by folder" }),
    );

    expect(await screen.findByTestId("group-support")).toBeVisible();
    expect(screen.getByText("Golden refunds")).toBeVisible();
    expect(screen.queryByText("Billing triage")).toBeNull();

    const applyCalls = queryCalls().slice(callsBeforeApply);
    expect(
      applyCalls.some(
        ([, cfg]) =>
          cfg?.params?.filters === GOLDEN_TAG_FILTER &&
          cfg?.params?.group_by === "folder",
      ),
    ).toBe(true);

    // Delete the saved view -> focus must NOT drop to document.body, and Undo restores it
    fireEvent.click(screen.getByRole("button", { name: "View options" }));
    const deleteDialog = within(
      screen.getByRole("dialog", { name: "View options" }),
    );
    const deleteBtn = deleteDialog.getByRole("button", {
      name: "Delete Golden by folder",
    });
    deleteBtn.focus();
    fireEvent.click(deleteBtn);

    await waitFor(() =>
      expect(
        deleteDialog.queryByRole("button", { name: "Golden by folder" }),
      ).toBeNull(),
    );
    expect(document.activeElement).not.toBe(document.body);

    const deleteToast = h.toastCalls.find(
      (c) => c.opts?.key === "view-deleted",
    );
    expect(deleteToast).toBeDefined();
    await deleteToast.opts.undo.onUndo();

    expect(
      await deleteDialog.findByRole("button", { name: "Golden by folder" }),
    ).toBeVisible();

    // Never called the grid-only /model-hub/r3/saved-views/ endpoint with datasetList
    expect(
      h.get.mock.calls.some(([url]) => url === endpoints.develop.r3.savedViews),
    ).toBe(false);
  });
});
