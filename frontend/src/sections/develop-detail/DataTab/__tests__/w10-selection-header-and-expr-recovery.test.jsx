import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { HelmetProvider } from "react-helmet-async";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AllCommunityModule, ModuleRegistry } from "ag-grid-community";
import { AllEnterpriseModule } from "ag-grid-enterprise";

const { net, state, Null, Pass } = vi.hoisted(() => ({
  net: { get: vi.fn() },
  state: { api: null },
  Null: () => null,
  Pass: ({ children }) => children,
}));

vi.mock("src/utils/axios", () => ({
  default: { get: (...args) => net.get(...args), put: vi.fn() },
  endpoints: {
    develop: {
      getDatasetDetail: (id) => `/datasets/${id}/detail/`,
      updateDataset: (id) => `/datasets/${id}/`,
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
import {
  clearDataGridFilters,
  getDataGridView,
} from "../DataGrid/useDataGridView";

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

  it("renders a Clear filter button on a 400 filter error screen", () => {
    const onClearFilter = vi.fn();
    render(
      <MemoryRouter>
        <DatasetReadError
          error={{ statusCode: 400, result: "Invalid expression syntax" }}
          onRetry={vi.fn()}
          onClearFilter={onClearFilter}
        />
      </MemoryRouter>,
    );

    const alert = screen.getByRole("alert");
    expect(alert).toHaveTextContent("Could not load dataset");
    expect(alert).toHaveTextContent("Invalid expression syntax");
    fireEvent.click(screen.getByRole("button", { name: "Clear filter" }));
    expect(onClearFilter).toHaveBeenCalledOnce();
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
    ).toHaveTextContent("Could not load dataset");
    const clearBtn = screen.getByRole("button", { name: "Clear filter" });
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
