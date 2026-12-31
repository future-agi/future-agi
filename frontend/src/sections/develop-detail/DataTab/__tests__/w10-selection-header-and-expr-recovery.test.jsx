import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import {
  BrowserRouter,
  MemoryRouter,
  Route,
  Routes,
  useLocation,
} from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AllCommunityModule, ModuleRegistry } from "ag-grid-community";
import { AllEnterpriseModule } from "ag-grid-enterprise";

const { net, state, Null, Pass } = vi.hoisted(() => ({
  // `versions`: the version routes, for the tests that read versions.
  net: { get: vi.fn(), versions: undefined },
  state: { api: null, versionUrl: null },
  Null: () => null,
  Pass: ({ children }) => children,
}));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => net.get(...args), put: vi.fn() },
  endpoints: {
    develop: {
      getDatasetDetail: (id) => `/datasets/${id}/detail/`,
      updateDataset: (id) => `/datasets/${id}/`,
      get versions() {
        return net.versions;
      },
    },
  },
}));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    setGridApi: (api) => {
      state.api = api;
    },
    setRefetchTable: () => {},
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => undefined }));
vi.mock("../developDataGrid.css", () => ({}));
vi.mock("src/api/develop/develop-detail", async (original) => ({
  ...(await original()),
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/sections/common/EvaluationDrawer/getEvalsList", () => ({
  useEvalsList: () => ({ data: undefined }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("../common", async (original) => ({
  ...(await original()),
  getColumnConfig: ({ eachCol }) => ({
    field: eachCol.id,
    colId: eachCol.id,
    headerName: eachCol.name,
  }),
}));
vi.mock("../DataTabStatusBar", () => ({ default: Null }));
vi.mock("../DevelopFilters/DevelopFilterBox", () => ({ default: Null }));
vi.mock("../TopBanner", () => ({ default: Null }));
vi.mock("../AddRowData", () => ({ default: Null }));
vi.mock("../EditColumnName", () => ({ default: Null }));
vi.mock("../EditColumnType", () => ({ default: Null }));
vi.mock("../DeleteColumn", () => ({ default: Null }));
vi.mock("../AddEvaluationFeeback/AddEvaluationFeeback", () => ({
  default: Null,
}));
vi.mock("../ImprovePrompt/ImprovePrompt", () => ({ default: Null }));
vi.mock("../DoubleClickEditCell/DoubleClickEditCell", () => ({
  default: Null,
}));
vi.mock("src/components/PdfPreviewDrawer", () => ({ default: Null }));
vi.mock(
  "src/sections/common/DevelopCellRenderer/EvaluateCellRenderer/CompositeEvalDialog",
  () => ({ default: Null }),
);
vi.mock(
  "src/components/custom-audio/context-provider/AudioPlaybackContext",
  () => ({ AudioPlaybackProvider: Pass }),
);
vi.mock("../../Common/SingleImageViewer/SingleImageViewerProvider", () => ({
  default: Pass,
}));
vi.mock("../../Common/MultiImageViewer", () => ({
  MultiImageViewerProvider: Pass,
}));
vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/RunningSkeletonRenderer",
  () => ({ default: Null }),
);
vi.mock("../DataTabLayout", () => ({ default: Pass }));
vi.mock("../Splits/ManageSplitsDialog", () => ({ default: Null }));
vi.mock("../RerunDependentColumns", () => ({ default: Null }));
vi.mock("../DataGrid/SystemFilterPills", () => ({ default: Null }));
vi.mock("src/sections/common/Preview/SameOnEveryRowLine", () => ({
  default: Null,
}));

import DevelopDataV2, { SelectionHeader } from "../DevelopDataV2";
import { DatasetReadError } from "../DatasetNotFound";
import { paths } from "src/routes/paths";
import {
  useDevelopFilterStore,
  useDevelopSearchStore,
  useDevelopSelectedRowsStore,
} from "../../states";
import {
  clearDataGridFilters,
  getDataGridView,
  useDataGridViewStore,
} from "../DataGrid/useDataGridView";
import useVersionUrl from "../Versions/useVersionUrl";
import { useAsOfViewStore } from "../Versions/versionedSource";

ModuleRegistry.registerModules([AllCommunityModule, AllEnterpriseModule]);

function LocationProbe() {
  const loc = useLocation();
  return <div data-testid="location-search">{loc.search}</div>;
}

describe("SelectionHeader (P2-4)", () => {
  afterEach(() => {
    cleanup();
  });

  const makeApi = (initial = { selectAll: false, toggledNodes: [] }) => {
    let current = { ...initial };
    const listeners = new Map();
    const emit = (name) => {
      (listeners.get(name) ?? []).forEach((fn) => fn());
    };
    return {
      getServerSideSelectionState: vi.fn(() => current),
      setServerSideSelectionState: vi.fn((next) => {
        current = { ...next };
        emit("selectionChanged");
      }),
      getGridOption: vi.fn((key) =>
        key === "context" ? { totalRowCount: 3 } : undefined,
      ),
      addEventListener: vi.fn((name, fn) => {
        if (!listeners.has(name)) listeners.set(name, []);
        listeners.get(name).push(fn);
      }),
      removeEventListener: vi.fn((name, fn) => {
        listeners.set(
          name,
          (listeners.get(name) ?? []).filter((item) => item !== fn),
        );
      }),
      isDestroyed: vi.fn(() => false),
      _setState: (next) => {
        current = { ...next };
        emit("selectionChanged");
      },
    };
  };

  it("renders a visible accessible checkbox and toggles select-all / deselect-all", () => {
    const api = makeApi({ selectAll: false, toggledNodes: [] });
    render(<SelectionHeader api={api} />);

    const checkbox = screen.getByRole("checkbox", { name: "Select all rows" });
    expect(checkbox).not.toBeChecked();

    fireEvent.click(checkbox);
    expect(api.setServerSideSelectionState).toHaveBeenCalledWith({
      selectAll: true,
      toggledNodes: [],
    });
    expect(
      screen.getByRole("checkbox", { name: "Deselect all rows" }),
    ).toBeChecked();

    fireEvent.click(checkbox);
    expect(api.setServerSideSelectionState).toHaveBeenLastCalledWith({
      selectAll: false,
      toggledNodes: [],
    });
    expect(
      screen.getByRole("checkbox", { name: "Select all rows" }),
    ).not.toBeChecked();
  });

  it("reflects indeterminate state on partial selection and selects all on click", () => {
    const api = makeApi({ selectAll: false, toggledNodes: ["r1"] });
    render(<SelectionHeader api={api} />);

    const checkbox = screen.getByRole("checkbox", { name: "Select all rows" });
    expect(checkbox).not.toBeChecked();
    expect(checkbox).toHaveAttribute("data-indeterminate", "true");

    fireEvent.click(checkbox);
    expect(api.setServerSideSelectionState).toHaveBeenCalledWith({
      selectAll: true,
      toggledNodes: [],
    });
    expect(checkbox).toBeChecked();
    expect(checkbox).toHaveAttribute("data-indeterminate", "false");
  });
});

describe("DatasetReadError and malformed ?expr= recovery (P2-5)", () => {
  let client;

  beforeEach(() => {
    state.api = null;
    clearDataGridFilters("dataset-expr");
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    net.get.mockReset();
    net.get.mockImplementation(async (_url, { params }) => {
      if (!params.column_config_only) {
        const filters = JSON.parse(params.filters ?? "[]");
        const expr = filters.find((f) => f.column_id === "system:expression");
        if (expr?.filter_config?.filter_value) {
          throw {
            statusCode: 400,
            result: "Unknown field in expression",
          };
        }
      }
      return {
        data: {
          result: {
            column_config: [
              { id: "col-a", name: "question", status: "Completed" },
            ],
            table: [
              {
                row_id: "recovered-row",
                "col-a": { cell_value: "clean row" },
              },
            ],
            metadata: { total_rows: 1 },
          },
        },
      };
    });
  });

  afterEach(() => {
    cleanup();
    client.clear();
    clearDataGridFilters("dataset-expr");
  });

  it("renders a Clear filters button and Back to Datasets on a 400 filter error screen", () => {
    const onClearFilters = vi.fn();
    render(
      <MemoryRouter>
        <DatasetReadError
          error={{ statusCode: 400, result: "Invalid expression syntax" }}
          onRetry={vi.fn()}
          onClearFilters={onClearFilters}
        />
      </MemoryRouter>,
    );

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Could not filter these rows");
    expect(alert).toHaveTextContent("Invalid expression syntax");
    fireEvent.click(screen.getByRole("button", { name: "Clear filters" }));
    expect(onClearFilters).toHaveBeenCalledOnce();
    expect(
      screen.getByRole("link", { name: "Back to Datasets" }),
    ).toHaveAttribute("href", paths.dashboard.develop);
    expect(screen.queryByRole("button", { name: "Retry" })).toBeNull();
  });

  it("renders Retry, Clear filters, and Back to Datasets on a 500 error with active filter", () => {
    const onRetry = vi.fn();
    const onClearFilters = vi.fn();
    render(
      <MemoryRouter>
        <DatasetReadError
          error={{ statusCode: 500, message: "Internal Server Error" }}
          onRetry={onRetry}
          onClearFilters={onClearFilters}
        />
      </MemoryRouter>,
    );

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Could not load dataset");

    const retryBtn = screen.getByRole("button", { name: "Retry" });
    const clearBtn = screen.getByRole("button", { name: "Clear filters" });
    const backLink = screen.getByRole("link", { name: "Back to Datasets" });

    expect(retryBtn).toBeInTheDocument();
    expect(clearBtn).toBeInTheDocument();
    expect(backLink).toHaveAttribute("href", paths.dashboard.develop);

    fireEvent.click(retryBtn);
    expect(onRetry).toHaveBeenCalledOnce();
    fireEvent.click(clearBtn);
    expect(onClearFilters).toHaveBeenCalledOnce();
  });

  it("keeps Retry when a filter only read too much in time (503)", () => {
    render(
      <MemoryRouter>
        <DatasetReadError
          error={{ statusCode: 503, result: "This filter took too long." }}
          onRetry={vi.fn()}
          onClearFilters={vi.fn()}
        />
      </MemoryRouter>,
    );

    expect(screen.getByRole("alert")).toHaveTextContent(
      "This filter took too long.",
    );
    ["Clear filters", "Retry"].forEach((name) =>
      expect(screen.getByRole("button", { name })).toBeInTheDocument(),
    );
    expect(
      screen.getByRole("link", { name: "Back to Datasets" }),
    ).toBeInTheDocument();
  });

  it("renders Retry and Back to Datasets without Clear filters on a 500 error with no active filter", () => {
    const onRetry = vi.fn();
    render(
      <MemoryRouter>
        <DatasetReadError
          error={{ statusCode: 500, message: "Internal Server Error" }}
          onRetry={onRetry}
        />
      </MemoryRouter>,
    );

    expect(screen.getByRole("button", { name: "Retry" })).toBeInTheDocument();
    expect(
      screen.getByRole("link", { name: "Back to Datasets" }),
    ).toHaveAttribute("href", paths.dashboard.develop);
    expect(screen.queryByRole("button", { name: "Clear filters" })).toBeNull();
  });

  it("clears malformed ?expr= from store and URL and refetches cleanly", async () => {
    render(
      <QueryClientProvider client={client}>
        <HelmetProvider>
          <MemoryRouter
            initialEntries={["/develop/dataset-expr?tab=data&expr=bad((expr"]}
          >
            <Routes>
              <Route
                path="/develop/:dataset"
                element={
                  <>
                    <LocationProbe />
                    <DevelopDataV2 />
                  </>
                }
              />
            </Routes>
          </MemoryRouter>
        </HelmetProvider>
      </QueryClientProvider>,
    );

    expect(
      await screen.findByRole("alert", {}, { timeout: 5000 }),
    ).toHaveTextContent("Could not filter these rows");
    const clearBtn = screen.getByRole("button", { name: "Clear filters" });
    fireEvent.click(clearBtn);

    await waitFor(
      () => {
        const search = screen.getByTestId("location-search").textContent ?? "";
        expect(new URLSearchParams(search).get("expr")).toBeNull();
        expect(getDataGridView("dataset-expr").expression).toBeNull();
        const rows = [];
        state.api?.forEachNode((node) => rows.push(node.data?.row_id));
        expect(rows).toContain("recovered-row");
      },
      { timeout: 5000 },
    );
    expect(screen.queryByRole("alert")).toBeNull();
  });
});

describe("Select-All invalidation on dataset filter changes", () => {
  const DATASET_ID = "dataset-filter-selection";
  let client;

  const makeRows = (start, count) =>
    Array.from({ length: count }, (_, idx) => ({
      row_id: `row-${start + idx}`,
      "col-a": { cell_value: `value-${start + idx}` },
    }));

  const mountGrid = (initialUrl = `/develop/${DATASET_ID}?tab=data`) =>
    render(
      <QueryClientProvider client={client}>
        <HelmetProvider>
          <MemoryRouter initialEntries={[initialUrl]}>
            <Routes>
              <Route path="/develop/:dataset" element={<DevelopDataV2 />} />
            </Routes>
          </MemoryRouter>
        </HelmetProvider>
      </QueryClientProvider>,
    );

  beforeEach(() => {
    state.api = null;
    clearDataGridFilters(DATASET_ID);
    useDevelopSelectedRowsStore.setState({ selectAll: false, toggledNodes: [] });
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    net.get.mockReset();
    net.get.mockImplementation(async (_url, { params }) => {
      const page = Number(params?.current_page_index ?? 0);
      const filters = JSON.parse(params?.filters ?? "[]");
      const hasSearch = Boolean(params?.search);
      const filtered = filters.length > 0 || hasSearch;
      const totalRows = filtered ? 60 : 90;
      const start = page * 30;
      const pageCount = Math.max(0, Math.min(30, totalRows - start));
      return {
        data: {
          result: {
            column_config: [
              { id: "col-a", name: "question", status: "Completed" },
            ],
            table: makeRows(start, pageCount),
            metadata: { total_rows: totalRows },
          },
        },
      };
    });
  });

  afterEach(() => {
    cleanup();
    client.clear();
    clearDataGridFilters(DATASET_ID);
    useDevelopSelectedRowsStore.setState({ selectAll: false, toggledNodes: [] });
  });

  it("clears Select-All in both grid API and store when any active filter changes", async () => {
    mountGrid();

    await waitFor(
      () => {
        expect(state.api).toBeTruthy();
        const ids = [];
        state.api.forEachNode((node) => {
          if (node.data?.row_id) ids.push(node.data.row_id);
        });
        expect(ids.length).toBeGreaterThan(0);
      },
      { timeout: 5000 },
    );

    const selectAllAndVerify = async () => {
      act(() => {
        state.api.setServerSideSelectionState({
          selectAll: true,
          toggledNodes: [],
        });
      });
      await waitFor(() => {
        expect(state.api.getServerSideSelectionState()).toEqual({
          selectAll: true,
          toggledNodes: [],
        });
        expect(useDevelopSelectedRowsStore.getState()).toMatchObject({
          selectAll: true,
          toggledNodes: [],
        });
      });
    };

    const expectSelectionCleared = async () => {
      await waitFor(() => {
        expect(state.api.getServerSideSelectionState()).toEqual({
          selectAll: false,
          toggledNodes: [],
        });
        expect(useDevelopSelectedRowsStore.getState()).toMatchObject({
          selectAll: false,
          toggledNodes: [],
        });
      });
    };

    // 1. Column filter added, select-all, then removed
    act(() => {
      useDevelopFilterStore.getState().setFilters([
        {
          id: "f-col",
          columnId: "col-a",
          filterConfig: {
            filterType: "text",
            filterOp: "equals",
            filterValue: "value-0",
          },
          _meta: { parentProperty: "" },
        },
      ]);
    });
    await selectAllAndVerify();
    act(() => {
      useDevelopFilterStore.getState().resetFilters();
    });
    await expectSelectionCleared();

    // 2. Failed-only toggled off after select-all
    act(() => {
      useDataGridViewStore.getState().patch(DATASET_ID, { failedOnly: true });
    });
    await selectAllAndVerify();
    act(() => {
      useDataGridViewStore.getState().patch(DATASET_ID, { failedOnly: false });
    });
    await expectSelectionCleared();

    // 3. Splits changed after select-all
    act(() => {
      useDataGridViewStore
        .getState()
        .patch(DATASET_ID, { splitIds: ["split-1"] });
    });
    await selectAllAndVerify();
    act(() => {
      useDataGridViewStore.getState().patch(DATASET_ID, { splitIds: [] });
    });
    await expectSelectionCleared();

    // 4. Expression filter cleared after select-all
    act(() => {
      useDataGridViewStore
        .getState()
        .patch(DATASET_ID, { expression: "score > 0.5" });
    });
    await selectAllAndVerify();
    act(() => {
      useDataGridViewStore.getState().patch(DATASET_ID, { expression: null });
    });
    await expectSelectionCleared();

    // 5. Search query changed after select-all
    act(() => {
      useDevelopSearchStore.getState().setSearch("value-1");
    });
    await selectAllAndVerify();
    act(() => {
      useDevelopSearchStore.getState().setSearch("");
    });
    await expectSelectionCleared();
  });

  it("keeps Select-All intact during pagination and non-filter view changes under the same filter", async () => {
    mountGrid(`/develop/${DATASET_ID}?tab=data&failed=1`);

    await waitFor(
      () => {
        expect(state.api).toBeTruthy();
        expect(getDataGridView(DATASET_ID).failedOnly).toBe(true);
        const ids = [];
        state.api.forEachNode((node) => {
          if (node.data?.row_id) ids.push(node.data.row_id);
        });
        expect(ids.length).toBeGreaterThan(0);
      },
      { timeout: 5000 },
    );

    act(() => {
      state.api.setServerSideSelectionState({
        selectAll: true,
        toggledNodes: [],
      });
    });

    await waitFor(() => {
      expect(useDevelopSelectedRowsStore.getState()).toMatchObject({
        selectAll: true,
        toggledNodes: [],
      });
    });

    // Non-filter view updates (density) and loading page 2 under the same
    // filter must NOT clear Select-All.
    const datasource = state.api.getGridOption("serverSideDatasource");
    const page2Success = vi.fn();
    const page2Fail = vi.fn();
    await act(async () => {
      useDataGridViewStore.getState().patch(DATASET_ID, { density: "tall" });
      await datasource.getRows({
        api: state.api,
        request: { startRow: 30, endRow: 60, sortModel: [] },
        success: page2Success,
        fail: page2Fail,
      });
    });

    expect(page2Fail).not.toHaveBeenCalled();
    expect(page2Success).toHaveBeenCalledWith(
      expect.objectContaining({ rowCount: 60 }),
    );
    expect(
      net.get.mock.calls.some(
        ([, cfg]) => Number(cfg?.params?.current_page_index) === 1,
      ),
    ).toBe(true);

    expect(state.api.getServerSideSelectionState()).toEqual({
      selectAll: true,
      toggledNodes: [],
    });
    expect(useDevelopSelectedRowsStore.getState()).toMatchObject({
      selectAll: true,
      toggledNodes: [],
    });
  });
});

describe("Select-All invalidation on version view changes", () => {
  const DATASET_ID = "dataset-version-selection";
  const V1_TABLE = `/datasets/${DATASET_ID}/versions/id-1/table/`;
  let client;

  // The page's own version switch (the banner's Back to latest).
  function VersionUrlProbe() {
    state.versionUrl = useVersionUrl();
    return null;
  }

  // The grid reads `?version=` from window.location, so use the real URL.
  const mountGrid = async (query = "") => {
    window.history.replaceState(
      {},
      "",
      `/develop/${DATASET_ID}?tab=data${query}`,
    );
    render(
      <QueryClientProvider client={client}>
        <HelmetProvider>
          <BrowserRouter>
            <Routes>
              <Route
                path="/develop/:dataset"
                element={
                  <>
                    <VersionUrlProbe />
                    <DevelopDataV2 />
                  </>
                }
              />
            </Routes>
          </BrowserRouter>
        </HelmetProvider>
      </QueryClientProvider>,
    );
    await waitFor(
      () => {
        const ids = [];
        state.api?.forEachNode((node) => {
          if (node.data?.row_id) ids.push(node.data.row_id);
        });
        expect(ids).toEqual(["row-1", "row-2"]);
      },
      { timeout: 5000 },
    );
  };

  const expectSelectAll = (selectAll) =>
    waitFor(() => {
      expect(state.api.getServerSideSelectionState()).toEqual({
        selectAll,
        toggledNodes: [],
      });
      expect(useDevelopSelectedRowsStore.getState()).toMatchObject({
        selectAll,
        toggledNodes: [],
      });
    });
  const selectAllRows = async () => {
    act(() => {
      state.api.setServerSideSelectionState({
        selectAll: true,
        toggledNodes: [],
      });
    });
    await expectSelectAll(true);
  };
  const setView = (patch, datasetId = DATASET_ID) =>
    act(() => {
      useAsOfViewStore.getState().setView(datasetId, patch);
    });

  beforeEach(() => {
    state.api = null;
    state.versionUrl = null;
    net.versions = {
      list: (id) => `/datasets/${id}/versions/`,
      table: (id, version) => `/datasets/${id}/versions/${version}/table/`,
    };
    clearDataGridFilters(DATASET_ID);
    useAsOfViewStore.setState({ views: {} });
    client = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    net.get.mockReset();
    net.get.mockImplementation(async (url) =>
      url === `/datasets/${DATASET_ID}/versions/`
        ? {
            data: {
              result: {
                versions: [
                  { id: "id-2", number: 2, is_latest: true },
                  { id: "id-1", number: 1 },
                ],
                offset: 0,
                limit: 100,
                has_more: false,
              },
            },
          }
        : {
            data: {
              result: {
                column_config: [
                  { id: "col-a", name: "question", status: "Completed" },
                ],
                table: ["row-1", "row-2"].map((row_id) => ({
                  row_id,
                  "col-a": { cell_value: row_id },
                })),
                metadata: { total_rows: 2 },
              },
            },
          },
    );
  });

  afterEach(() => {
    cleanup();
    client.clear();
    net.versions = undefined;
    clearDataGridFilters(DATASET_ID);
    useAsOfViewStore.setState({ views: {} });
    window.history.replaceState({}, "", "/");
  });

  it("draws one select-all checkbox in the grid header, and it works", async () => {
    await mountGrid();
    const header = document.querySelector(
      '.ag-header-cell[col-id="ag-Grid-SelectionColumn"]',
    );
    const boxes = header.querySelectorAll('input[type="checkbox"]');
    expect(boxes).toHaveLength(1);
    expect(boxes[0]).toHaveAttribute("aria-label", "Select all rows");
    fireEvent.click(boxes[0]);
    await expectSelectAll(true);
  });

  it("turns off filters a linked version can't answer, and never sends them", async () => {
    await mountGrid("&version=1&failed=1");
    await waitFor(() =>
      expect(getDataGridView(DATASET_ID).failedOnly).toBe(false),
    );
    const versionReads = net.get.mock.calls.filter(([url]) => url === V1_TABLE);
    expect(versionReads.length).toBeGreaterThan(0);
    versionReads.forEach(([, { params }]) =>
      expect(params.filters).toBe("[]"),
    );
  });

  it("clears Select-All when going from v1 back to latest", async () => {
    await mountGrid("&version=1");
    expect(net.get.mock.calls.map(([url]) => url)).toContain(V1_TABLE);
    await selectAllRows();

    act(() => state.versionUrl.viewVersion(null));

    expect(window.location.search).not.toContain("version=");
    await expectSelectAll(false);
  });

  it("clears Select-All when Rows added after v1 is set or cleared", async () => {
    await mountGrid();
    await selectAllRows();
    setView({ addedSince: 1 });
    await expectSelectAll(false);

    await selectAllRows();
    setView({ addedSince: null });
    await expectSelectAll(false);
  });

  it("clears Select-All when a version's change or compare chip changes", async () => {
    await mountGrid("&version=1");
    await selectAllRows();
    setView({ change: "modified" });
    await expectSelectAll(false);

    await selectAllRows();
    setView({ compare: "in" });
    await expectSelectAll(false);
  });

  it("keeps Select-All when another dataset's version view changes", async () => {
    await mountGrid();
    await selectAllRows();
    setView({ addedSince: 1 }, "another-dataset");
    await expectSelectAll(true);
  });
});
