import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { QueryClient, QueryObserver } from "@tanstack/react-query";
import axios from "src/utils/axios";
import { getDatasetQueryOptions } from "src/api/develop/develop-detail";
import { invalidateAfterVersionChange } from "src/api/develop/dataset-versions";
import { getDataSource } from "../DevelopDataV2";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { ...actual.default, get: vi.fn() } };
});

const DATASET = "ds-1";
let server;
let client;

const tableResponse = () => ({
  data: {
    result: {
      table: [{ row_id: "r1", col: { cell_value: server.value } }],
      metadata: { total_rows: 1 },
      column_config: [],
    },
  },
});

// Every table read answers after a tick, like the network does.
const slowTable = () =>
  new Promise((resolve) => setTimeout(() => resolve(tableResponse()), 20));

beforeEach(() => {
  server = { value: "old" };
  client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  axios.get.mockImplementation(() => slowTable());
});

afterEach(() => {
  client.clear();
  vi.clearAllMocks();
});

const openGrid = () => {
  const source = getDataSource(
    client,
    DATASET,
    vi.fn(),
    vi.fn(),
    vi.fn(),
    { current: null },
    false,
  );
  const loaded = [];
  const readPage = () =>
    new Promise((resolve) => {
      source.getRows({
        api: { setGridOption: vi.fn() },
        request: { startRow: 0, sortModel: [] },
        success: (page) => {
          loaded.push(page.rowData[0].col.cell_value);
          resolve();
        },
        fail: vi.fn(),
      });
    });
  return { loaded, readPage, source };
};

it("reloads the page after a saved version while a refetch is in flight", async () => {
  const { loaded, readPage, source } = openGrid();
  // The grid's own table query is observed (the filter box and the status
  // bar keep it active), so invalidating it refetches at once.
  const observer = new QueryObserver(
    client,
    getDatasetQueryOptions(DATASET, 0, [], [], "", { enabled: true }),
  );
  const unsubscribe = observer.subscribe(() => {});
  await readPage();
  expect(loaded).toEqual(["old"]);

  server.value = "saved";
  // PendingChangesGate.onSaved -> refreshGrid: invalidate, refetch the table
  // query, then reload the grid's blocks (refreshServerSide -> getRows).
  invalidateAfterVersionChange(client, DATASET);
  client.invalidateQueries({ queryKey: ["dataset-detail"] });
  observer.refetch();
  const reload = readPage();
  // The rename that follows (and the dialogs' own invalidations) invalidate
  // the same keys again while that read is still in flight.
  client.invalidateQueries({ queryKey: ["dataset-detail"] });
  const settled = await Promise.race([
    reload.then(() => true),
    new Promise((resolve) => setTimeout(() => resolve(false), 1000)),
  ]);
  unsubscribe();
  source.destroy();

  expect(settled).toBe(true);
  expect(loaded.at(-1)).toBe("saved");
});
