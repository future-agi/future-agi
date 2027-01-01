// A window that a cell of the dataset grid opened (Upload File, Delete File)
// stays open while the grid gets new column definitions. The column averages
// arrive after the table and change every definition. AG Grid copies a
// definition's plain objects, so a React.memo cell renderer became a new
// component each time, and React built the cell, and its window, anew.
import React from "react";
import {
  act,
  fireEvent,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { render } from "src/utils/test-utils";
import { Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { net, grid, Null, Pass } = vi.hoisted(() => ({
  net: { get: vi.fn(), post: vi.fn(), releaseAverages: null },
  grid: { api: null },
  Null: () => null,
  Pass: ({ children }) => children,
}));

vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: {
    get: (...args) => net.get(...args),
    post: (...args) => net.post(...args),
    put: vi.fn(() => Promise.resolve({ data: {} })),
  },
}));
// Write a cell at once: a staged edit would stay in the change-set store and
// change the next test's cells.
vi.mock("src/sections/develop/realBackendCaps", async (original) => ({
  ...(await original()),
  gridWritesClassic: () => true,
}));
vi.mock("../DataTabLayout", () => ({ default: Pass }));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    setGridApi: (api) => {
      grid.api = api;
    },
    setRefetchTable: () => {},
    refreshGrid: () => {},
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

import CustomCellRender from "src/sections/common/DevelopCellRenderer/CustomCellRender";
import { AG_GRID_MODE_OVERRIDE } from "src/utils/ag-grid-license";
import DevelopDataV2 from "../DevelopDataV2";

const COLUMNS = [
  {
    id: "col-doc",
    name: "handbook",
    data_type: "document",
    origin_type: "OTHERS",
    source_id: null,
    is_frozen: null,
    is_visible: true,
    average_score: null,
    status: "Completed",
    metadata: {},
    role: "input",
  },
];
const rows = () => [
  { row_id: "row-1", order: 0, "col-doc": { cell_value: "", status: "pass" } },
  {
    row_id: "row-2",
    order: 1,
    "col-doc": {
      cell_value: "data:text/plain;name=notes.txt;base64,aGVsbG8=",
      status: "pass",
    },
  },
];

beforeEach(() => {
  grid.api = null;
  net.releaseAverages = null;
  net.post.mockReset();
  net.post.mockResolvedValue({ data: {} });
  net.get.mockReset();
  net.get.mockImplementation((url, { params } = {}) => {
    if (url.endsWith("/access/"))
      return Promise.resolve({
        data: { me: { perms: { view: true, edit: true, run: true } } },
      });
    if (!url.includes("/get-dataset-table/"))
      return Promise.resolve({ data: { result: {} } });
    if (params?.column_config_only)
      return new Promise((resolve) => {
        net.releaseAverages = () =>
          resolve({ data: { result: { column_config: COLUMNS } } });
      });
    return Promise.resolve({
      data: {
        result: {
          column_config: COLUMNS,
          table: rows(),
          metadata: { total_rows: 2 },
        },
      },
    });
  });
});

afterEach(() => {
  globalThis[AG_GRID_MODE_OVERRIDE] = "enterprise";
});

const settle = (ms, run) =>
  act(async () => {
    run?.();
    await new Promise((resolve) => setTimeout(resolve, ms));
  });

// The table is on screen and the averages are still on their way.
const openTable = async () => {
  window.history.pushState({}, "", "/dashboard/develop/dataset-1");
  render(
    <Routes>
      <Route path="/dashboard/develop/:dataset" element={<DevelopDataV2 />} />
    </Routes>,
  );
  const uploadLink = await screen.findByText(
    "Upload file",
    {},
    { timeout: 10000 },
  );
  await waitFor(() => expect(net.releaseAverages).toBeTruthy());
  return uploadLink;
};

const cellDef = () => grid.api.getColumn("col-doc").getColDef();

const averagesArrive = async () => {
  const before = cellDef();
  await settle(500, net.releaseAverages);
  // Without new column definitions this test would prove nothing.
  expect(cellDef()).not.toBe(before);
};

it("gives AG Grid a function as cell renderer, not a memo object it copies", () => {
  expect(typeof CustomCellRender).toBe("function");
});

describe.each(["enterprise", "community"])("on an AG Grid %s grid", (mode) => {
  beforeEach(() => {
    globalThis[AG_GRID_MODE_OVERRIDE] = mode;
  });

  it("keeps the upload window and its file, then uploads it", async () => {
    const uploadLink = await openTable();
    fireEvent.click(uploadLink);
    const dialog = await screen.findByRole("dialog");
    within(dialog).getByText("Upload File");
    const file = new File(["%PDF-1.4"], "guide.pdf", {
      type: "application/pdf",
    });
    await settle(100, () =>
      fireEvent.change(dialog.querySelector('input[type="file"]'), {
        target: { files: [file] },
      }),
    );
    within(dialog).getByText("guide.pdf");

    await averagesArrive();
    expect(screen.getByRole("dialog")).toBe(dialog);
    within(dialog).getByText("guide.pdf");
    expect(uploadLink).toBeInTheDocument();

    // What the poll of a running column and a finished run do to the grid.
    await settle(500, () => {
      grid.api.applyServerSideTransaction({ update: rows() });
      grid.api.refreshServerSide({ purge: false });
    });
    expect(screen.getByRole("dialog")).toBe(dialog);
    within(dialog).getByText("guide.pdf");

    await settle(300, () =>
      fireEvent.click(within(dialog).getByRole("button", { name: "Upload" })),
    );
    expect(net.post).toHaveBeenCalledOnce();
    expect(net.post).toHaveBeenCalledWith(
      "/model-hub/develops/dataset-1/update_cell_value/",
      expect.objectContaining({
        row_id: "row-1",
        column_id: "col-doc",
        new_value: expect.stringMatching(/^data:application\/pdf/),
      }),
    );
  });

  it("keeps the delete question of a stored file", async () => {
    await openTable();
    fireEvent.click(screen.getByRole("button", { name: "delete" }));
    const dialog = await screen.findByRole("dialog");
    within(dialog).getByText("Delete File");
    await averagesArrive();
    expect(screen.getByRole("dialog")).toBe(dialog);
  });
});
