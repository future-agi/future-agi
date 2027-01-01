// @vitest-environment jsdom
// The Datasets page on the real backend, with only the requests stubbed: every
// page read asks for no value lists, the Filter menu reads them when it opens,
// a list view can be shared by people who edit, and a row knows its folder.
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  waitFor,
} from "src/utils/test-utils";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { setRealBackendForTests } from "../realBackendCaps";
import { draggedDatasets, dropPlan } from "../organize/folderDrag";
import DevelopView from "../DevelopView";

const h = vi.hoisted(() => ({
  noop: () => {},
  Null: () => null,
  get: vi.fn(),
  role: "Owner",
  table: null,
  viewMenu: null,
}));

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: h.get } };
});
vi.mock("src/utils/Mixpanel", async (importOriginal) => ({
  ...(await importOriginal()),
  trackEvent: h.noop,
}));
vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: h.role }),
}));
vi.mock("src/components/iconify", async (importOriginal) => ({
  ...(await importOriginal()),
  default: h.Null,
}));
vi.mock("src/sections/common/ux/oneview/ViewMenu", async (importOriginal) => ({
  ...(await importOriginal()),
  ViewMenu: (props) => {
    h.viewMenu = props;
    return null;
  },
}));
vi.mock("../DuplicateDataset/DuplicateDataset", () => ({ default: h.Null }));
vi.mock("src/sections/develop-detail/BaseColumnsDrawer", () => ({
  default: h.Null,
}));
// The grid itself is not under test: its rows are.
vi.mock("src/components/data-table", async (importOriginal) => ({
  ...(await importOriginal()),
  DataTable: (props) => {
    h.table = props;
    return null;
  },
  DataTablePagination: h.Null,
}));

const QUERY = "/model-hub/datasets/query/";
// A row as datasets/query answers it (DatasetQueryItemSerializer).
const ROW = {
  id: "d1",
  name: "Tickets",
  description: "",
  tags: ["billing"],
  metadata: { tier: 1 },
  kind: "rows",
  starred: true,
  agent_ids: ["g1"],
  agents: [{ id: "g1", name: "Support Bot" }],
  folder: "support",
  folder_id: "f1",
  number_of_datapoints: 3,
  number_of_experiments: 0,
  number_of_optimisations: 0,
  derived_datasets: 0,
  created_at: "2026-12-20 10:00",
  dataset_type: "GenerativeLLM",
  created_by: "u1",
  created_by_name: "Asha Rao",
  source: "build",
  updated_at: "2026-12-21T10:00:00+00:00",
};
const answer = (params) => {
  const values = params.include_facets !== "false";
  return {
    status: true,
    result: {
      datasets: [ROW],
      total_pages: 1,
      total_count: 1,
      groups: null,
      folders: [],
      facets: values
        ? { tag: [{ value: "billing", label: "billing", count: 1 }] }
        : {},
      metadata_types: values ? { tier: "number" } : {},
      left_out: {},
    },
  };
};
const listReads = () =>
  h.get.mock.calls.filter(([url]) => url === QUERY).map(([, c]) => c.params);

let client;
const mount = () =>
  renderWithRouter(
    <QueryClientProvider client={client}>
      <DevelopView />
    </QueryClientProvider>,
    { route: "/dashboard/develop" },
  );

beforeEach(() => {
  window.localStorage.clear();
  window.sessionStorage.clear();
  h.role = "Owner";
  h.table = null;
  h.viewMenu = null;
  h.get.mockReset().mockImplementation(async (url, config) => {
    if (url === QUERY) return { data: answer(config.params) };
    if (url === "/api/capabilities/")
      return {
        data: {
          features: {
            dataset_stars: { allowed: true },
            dataset_metadata: { allowed: true },
          },
        },
      };
    return { data: { status: true, result: {} } };
  });
  setRealBackendForTests(true);
  setLaunchOverrideForTest({ launch: true });
  client = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  setRealBackendForTests(null);
  setLaunchOverrideForTest(null);
});

describe("the Datasets page on the real backend", () => {
  it("reads one page, whose rows carry what the page shows and edits", async () => {
    mount();
    await waitFor(() => expect(h.table?.data).toHaveLength(1));
    expect(h.table.data[0]).toMatchObject({
      starred: true,
      folder: "support",
      created_by_name: "Asha Rao",
      metadata: { tier: 1 },
      agent_ids: ["g1"],
    });
    for (const params of listReads())
      expect(params).toMatchObject({ page: 0, include_facets: "false" });

    // From "All datasets" a row can leave its folder, and not "join" it again.
    const dragged = draggedDatasets(h.table.data[0], []);
    expect(dropPlan(dragged, "")?.moving.map((d) => d.id)).toEqual(["d1"]);
    expect(dropPlan(dragged, "support")).toBeNull();
  });

  it("reads the filter's values when its menu opens, and offers them", async () => {
    mount();
    await waitFor(() => expect(h.table?.data).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    await waitFor(() =>
      expect(listReads()).toContainEqual({ page: 0, page_size: 1 }),
    );
    fireEvent.click(screen.getByRole("button", { name: "Add a condition" }));
    fireEvent.mouseDown(screen.getByLabelText("Field"));
    expect(
      await screen.findByRole("option", { name: "tier" }),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("option", { name: "Tag" }));
    const values = await screen.findByLabelText("Tag values");
    fireEvent.mouseDown(values);
    fireEvent.click(await screen.findByRole("option", { name: /billing/ }));
    await waitFor(() =>
      expect(listReads().some((p) => p.filters?.includes("billing"))).toBe(
        true,
      ),
    );
  });

  it.each([
    ["Owner", true],
    ["Admin", true],
    ["Member", true],
    ["Operator", false],
    ["Viewer", false],
  ])("lets %s share a view of the list: %s", async (role, canShare) => {
    h.role = role;
    mount();
    await waitFor(() => expect(h.viewMenu?.savedViews).toBeDefined());
    expect(h.viewMenu.savedViews.canShare).toBe(canShare);
  });

  it("marks View modified when Starred or sort changes and resets starred + search + sort on Reset view", async () => {
    renderWithRouter(
      <QueryClientProvider client={client}>
        <DevelopView />
      </QueryClientProvider>,
      { route: "/dashboard/develop?starred=1&q=Tickets&sort=name:asc" },
    );
    await waitFor(() => expect(h.table?.data).toHaveLength(1));
    expect(h.table.pinnedRight).toBe("actions");
    expect(h.table.showScrollbar).toBe(true);
    expect(h.viewMenu.isModified).toBe(true);
    h.viewMenu.onReset();
    await waitFor(() => expect(window.location.search).toBe(""));
    expect(h.viewMenu.isModified).toBe(false);
  });

  it("strips conflicting Starred=false filter when toggling Starred on from toolbar", async () => {
    const f = encodeURIComponent(
      JSON.stringify([
        {
          column_id: "starred",
          filter_config: {
            filter_type: "boolean",
            filter_op: "equals",
            filter_value: false,
          },
        },
      ]),
    );
    renderWithRouter(
      <QueryClientProvider client={client}>
        <DevelopView />
      </QueryClientProvider>,
      { route: `/dashboard/develop?f=${f}` },
    );
    await waitFor(() => expect(h.table?.data).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Starred" }));
    await waitFor(() => {
      const sp = new URLSearchParams(window.location.search);
      expect(sp.get("starred")).toBe("1");
      expect(sp.get("f")).toBeNull();
    });
  });

  it("merges facet metadataTypes into View columns catalog after Filter opens", async () => {
    mount();
    await waitFor(() => expect(h.table?.data).toHaveLength(1));
    fireEvent.click(screen.getByRole("button", { name: "Filter" }));
    await waitFor(() =>
      expect(
        h.viewMenu.columns.catalog.some((c) => c.id === "meta:tier"),
      ).toBe(true),
    );
  });
});
