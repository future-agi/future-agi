import React, { useEffect } from "react";
import { AllCommunityModule, ModuleRegistry } from "ag-grid-community";
import { ServerSideRowModelModule } from "ag-grid-enterprise";
import { AgGridReact } from "ag-grid-react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import { SnackbarProvider } from "notistack";
import { afterEach, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
  within,
} from "src/utils/test-utils";
import axios, { endpoints } from "src/utils/axios";
import { useDevelopDetailContext } from "../../../Context/DevelopDetailContext";
import DevelopDetailProvider from "../../../DevelopDetailProvider";
import { getColumnConfig } from "../../common";
import { getDataSource } from "../../DevelopDataV2";
import PendingChangesGate, { useOpenSaveVersion } from "../PendingChangesGate";
import { useChangeSetStore } from "../changeSetStore";
import { repaintForOps } from "../pendingRepaint";
import { useVersionDialogs } from "../versionDialogsStore";

vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ user: { name: "Ada" } }),
}));
vi.mock("src/sections/common/AddData/useProductionImportRefresh", () => ({
  default: () => {},
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));

ModuleRegistry.registerModules([AllCommunityModule, ServerSideRowModelModule]);

const DATASET = "11111111-1111-4111-8111-111111111111";
const ROW = "22222222-2222-4222-8222-222222222222";
const COLUMN = "33333333-3333-4333-8333-333333333333";
const VERSION = "44444444-4444-4444-8444-444444444444";
const VALUE = "This answer is now saved";
const VERSIONS_URL = endpoints.develop.versions.list(DATASET);
const TABLE_URL = endpoints.develop.getDatasetDetail(DATASET);
const column = {
  id: COLUMN,
  name: "Answer",
  origin_type: "OTHERS",
  data_type: "text",
  is_visible: true,
};

let client;
let gridRef;
const GridWithSave = () => {
  const { gridApi, setGridApi } = useDevelopDetailContext();
  const openSave = useOpenSaveVersion(DATASET);
  useEffect(() => {
    let prev = useChangeSetStore.getState().getOps(DATASET);
    return useChangeSetStore.subscribe((store) => {
      const next = store.getOps(DATASET);
      if (next !== prev) repaintForOps(gridApi.current, prev, next);
      prev = next;
    });
  }, [gridApi]);
  return (
    <>
      <div data-testid="dataset-grid" style={{ height: 300, width: 600 }}>
        <AgGridReact
          rowModelType="serverSide"
          cacheBlockSize={30}
          getRowId={({ data }) => data.row_id}
          suppressColumnVirtualisation
          suppressRowVirtualisation
          columnDefs={[
            getColumnConfig({
              eachCol: column,
              dataset: DATASET,
              queryClient: client,
              versioned: true,
            }),
          ]}
          onGridReady={({ api }) => {
            gridRef = gridApi;
            setGridApi(api);
            api.setGridOption(
              "serverSideDatasource",
              getDataSource(
                client,
                DATASET,
                () => {},
                () => {},
                () => {},
                { current: null },
                true,
              ),
            );
          }}
        />
      </div>
      <button type="button" onClick={() => openSave()}>
        Review &amp; save version
      </button>
      <PendingChangesGate />
    </>
  );
};

afterEach(() => {
  cleanup();
  client?.clear();
  useChangeSetStore.getState().discard(DATASET);
  useVersionDialogs.getState().closeSave();
  vi.restoreAllMocks();
  window.history.replaceState({}, "", "/");
});

it("keeps an edited cell visible after saving a version before the table responds", async () => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  let tableReads = 0;
  vi.spyOn(axios, "get").mockImplementation(async (url) => {
    if (url === VERSIONS_URL) {
      return {
        data: {
          status: true,
          result: {
            dataset_id: DATASET,
            versions: [],
            limit: 100,
            offset: 0,
            has_more: false,
          },
        },
      };
    }
    if (url !== TABLE_URL) throw new Error(`Unexpected GET ${url}`);
    tableReads += 1;
    if (tableReads > 1) return new Promise(() => {});
    return {
      data: {
        status: true,
        result: {
          table: [{ row_id: ROW, order: 0 }],
          column_config: [column],
          metadata: { total_rows: 1 },
        },
      },
    };
  });
  // POST versions/ returns version metadata and a temp-id map, not rows.
  const post = vi.spyOn(axios, "post").mockResolvedValue({
    status: 201,
    data: {
      status: true,
      result: {
        version: {
          id: VERSION,
          dataset: DATASET,
          parent_version: null,
          created_by: {
            id: "55555555-5555-4555-8555-555555555555",
            name: "Ada",
          },
          organization: "66666666-6666-4666-8666-666666666666",
          workspace: "77777777-7777-4777-8777-777777777777",
          content_hash: "a".repeat(64),
          description: "Fill in the answer",
          metadata: { snapshot_format: "dataset-rows-v1" },
          source_revision: "",
          created_at: "2026-11-29T12:00:00Z",
          updated_at: "2026-11-29T12:00:00Z",
          item_count: 1,
          tags: [],
          number: 1,
          is_latest: true,
          row_count: 1,
          counts: { added: 0, modified: 1, deleted: 0, split_changes: 0 },
          labels: [],
          environment_labels: [],
          label_moves: [],
        },
        row_id_map: {},
      },
    },
  });
  renderWithRouter(
    <QueryClientProvider client={client}>
      <SnackbarProvider>
        <Routes>
          <Route
            path="/develop/:dataset"
            element={
              <DevelopDetailProvider>
                <GridWithSave />
              </DevelopDetailProvider>
            }
          />
        </Routes>
      </SnackbarProvider>
    </QueryClientProvider>,
    { route: `/develop/${DATASET}` },
  );
  const grid = within(screen.getByTestId("dataset-grid"));
  await grid.findByText("Empty");
  act(() => {
    gridRef.current.getRowNode(ROW).setDataValue(COLUMN, VALUE, "edit");
  });
  await grid.findByText(VALUE);
  expect(post).not.toHaveBeenCalled();

  fireEvent.click(
    screen.getByRole("button", { name: "Review & save version" }),
  );
  fireEvent.click(await screen.findByTestId("save-version-submit"));
  await screen.findByText("Saved v1");
  expect(post).toHaveBeenCalledWith(VERSIONS_URL, {
    base_version_id: null,
    description: expect.any(String),
    operations: [
      { op: "update_cell", row_id: ROW, column_id: COLUMN, value: VALUE },
    ],
  });
  expect(useChangeSetStore.getState().getOps(DATASET)).toEqual([]);
  expect(grid.getByRole("gridcell")).toHaveTextContent(VALUE);
});
