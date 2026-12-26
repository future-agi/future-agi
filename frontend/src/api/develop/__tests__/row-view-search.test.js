import { beforeEach, describe, expect, it, vi } from "vitest";

const http = vi.hoisted(() => ({ post: vi.fn(), get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: http,
  endpoints: {
    develop: {
      getRowData: (id) => `/datasets/${id}/get-row-data/`,
      getDatasetDetail: (id) => `/datasets/${id}/table/`,
      versions: { table: (id, v) => `/datasets/${id}/versions/${v}/table/` },
    },
  },
}));
vi.mock("src/launch/launchSwitch", () => ({ isSurfaceShown: () => false }));
vi.mock("src/sections/develop-detail/DataTab/Versions/pendingRows", () => ({
  isPendingRowId: () => false,
}));
vi.mock("../dataset-versions", () => ({ parseVersionParam: () => null }));
import { fetchRowInView } from "../row-view";

const search = { key: "Needle", type: ["text", "image", "audio"] };
const current = { row_id: "matching-row", column: { cell_value: "Needle" } };
const missing = () => ({ response: { status: 404 } });

beforeEach(() => vi.resetAllMocks());

describe("searched dataset row detail", () => {
  it("preserves search and uses only the searched neighbors from the row API", async () => {
    http.post.mockResolvedValue({ data: { result: {
      current, next: { row_id: ["next-matching-row"] },
    } } });
    const row = await fetchRowInView("dataset", "matching-row", { search });
    expect(http.post).toHaveBeenCalledExactlyOnceWith(
      "/datasets/dataset/get-row-data/",
      { row_id: "matching-row", filters: [], sort: [], search },
    );
    expect(row.current).toEqual(current);
    expect(row.next).toEqual(["next-matching-row"]);
    expect(row.outside).toBe(false);
  });

  it("reads an outside-search row alone without leaking unfiltered neighbors", async () => {
    http.post.mockRejectedValueOnce(missing()).mockResolvedValueOnce({
      data: { result: { current, next: { row_id: ["not-a-match"] } } },
    });
    http.get.mockResolvedValue({ data: { result: { metadata: { total_rows: 2 } } } });
    const row = await fetchRowInView("dataset", "matching-row", { search });
    expect(http.post).toHaveBeenNthCalledWith(2, "/datasets/dataset/get-row-data/", {
      row_id: "matching-row", filters: [], sort: [],
    });
    expect(http.get.mock.calls[0][1].params.search).toBe(JSON.stringify(search));
    expect(row).toMatchObject({
      current, prev: [], next: [], outside: true, notFound: false,
      position: { index: null, total: 2 },
    });
  });

  it("reports a deleted row as not found after both reads return 404", async () => {
    http.post.mockRejectedValue(missing());
    http.get.mockResolvedValue({ data: { result: { metadata: { total_rows: 0 } } } });
    const row = await fetchRowInView("dataset", "deleted-row", { search });
    expect(row).toMatchObject({ current: null, next: [], notFound: true, outside: false });
  });

  it("does not disguise a contract failure as an outside-search row", async () => {
    const error = { response: { status: 400, data: { search: ["Unknown field."] } } };
    http.post.mockRejectedValue(error);
    await expect(fetchRowInView("dataset", "matching-row", { search })).rejects.toBe(error);
    expect(http.post).toHaveBeenCalledTimes(1);
    expect(http.get).not.toHaveBeenCalled();
  });

  it("sends no search after the grid search is cleared", async () => {
    http.post.mockResolvedValue({ data: { result: { current } } });
    await fetchRowInView("dataset", "matching-row");
    expect(http.post.mock.calls[0][1]).toEqual({
      row_id: "matching-row", filters: [], sort: [],
    });
  });
});

// GetRowDataView (model_hub/views/develop_dataset.py) applies the grid's own
// filters and refuses a sort that is not one of the dataset's columns.
describe("a grid narrowed or sorted by a system column", () => {
  const column = {
    column_id: "3f0c",
    filter_config: { filter_type: "text", filter_op: "equals", filter_value: "a" },
  };
  const splits = {
    column_id: "system:splits",
    filter_config: {
      filter_type: "categorical",
      filter_op: "in",
      filter_value: ["split-1"],
    },
  };

  it("asks for the row inside the same filters, so next is the grid's next", async () => {
    const saved = { ...current, row_meta: { split_ids: ["split-1"] } };
    http.post.mockResolvedValue({
      data: { result: { current: saved, next: { row_id: ["next-in-split"] } } },
    });
    const row = await fetchRowInView("dataset", "matching-row", {
      filters: [column, splits],
      sort: [],
    });
    expect(http.post).toHaveBeenCalledExactlyOnceWith(
      "/datasets/dataset/get-row-data/",
      { row_id: "matching-row", filters: [column, splits], sort: [] },
    );
    expect(row).toMatchObject({ current: saved, next: ["next-in-split"] });
    // The row carries its splits: nothing else is read for them.
    expect(http.get).not.toHaveBeenCalled();
  });

  it("leaves the order to the grid for a sort the row read refuses", async () => {
    http.post.mockResolvedValue({
      data: { result: { current, next: { row_id: ["by-row-number"] } } },
    });
    const row = await fetchRowInView("dataset", "matching-row", {
      filters: [splits],
      sort: [{ column_id: "system:order", type: "descending" }],
    });
    expect(http.post.mock.calls[0][1]).toEqual({
      row_id: "matching-row",
      filters: [splits],
      sort: [],
    });
    expect(row).toMatchObject({ current, prev: null, next: null });
  });

  it("keeps the row API's neighbours for the dataset's own sort", async () => {
    http.post.mockResolvedValue({
      data: { result: { current, next: { row_id: ["next-row"] } } },
    });
    const sort = [{ column_id: "3f0c", type: "ascending" }];
    const row = await fetchRowInView("dataset", "matching-row", { sort });
    expect(http.post.mock.calls[0][1].sort).toEqual(sort);
    expect(row.next).toEqual(["next-row"]);
  });
});

// get-row-data's strict request serializer (DatasetRowDataRequestSerializer)
// has no version; DatasetVersionTableQuerySerializer takes `row_ids`.
describe("a row as of an older version", () => {
  // One row of build_version_table (model_hub/services/dataset_version_table.py).
  const saved = {
    row_id: "row-1",
    order: 4,
    "3f0c": {
      cell_id: null,
      cell_value: "as it was",
      metadata: { response_time_ms: null, token_count: null, annotation: null },
      status: "pass",
      value_infos: [],
      feedback_info: {},
    },
    version_item_id: "item-1",
    row_meta: {
      source: null,
      split_ids: [],
      metadata: {},
      created_at: null,
      updated_at: null,
      change: { kind: "deleted_later", against: 6 },
    },
  };
  const table = (rows) => ({
    data: { status: true, result: { table: rows, column_config: [], metadata: {} } },
  });
  const nav = { versionId: "v4", compare: "since", change: null };

  it("reads the row from that version's table, never from get-row-data", async () => {
    http.get.mockResolvedValue(table([saved]));
    const row = await fetchRowInView("dataset", "row-1", nav);
    expect(http.post).not.toHaveBeenCalled();
    expect(http.get).toHaveBeenCalledExactlyOnceWith(
      "/datasets/dataset/versions/v4/table/",
      { params: { row_ids: "row-1", page_size: 1, compare: "since" } },
    );
    expect(row).toMatchObject({
      current: saved, prev: null, next: null, outside: false, notFound: false,
    });
  });

  it("opens a row the change filter leaves out as outside the set", async () => {
    http.get.mockResolvedValueOnce(table([])).mockResolvedValueOnce(table([saved]));
    const row = await fetchRowInView("dataset", "row-1", {
      ...nav, change: "modified",
    });
    expect(http.get.mock.calls.map(([, c]) => c.params.change)).toEqual([
      "modified", undefined,
    ]);
    expect(row).toMatchObject({
      current: saved, prev: [], next: [], outside: true, notFound: false,
    });
  });

  it("says a row that version does not have is not found", async () => {
    http.get.mockResolvedValue(table([]));
    const row = await fetchRowInView("dataset", "row-9", nav);
    expect(row).toMatchObject({ current: null, outside: false, notFound: true });
  });

  it("reports a version without saved rows as a failed read", async () => {
    const error = { response: { status: 409 } };
    http.get.mockRejectedValue(error);
    await expect(fetchRowInView("dataset", "row-1", nav)).rejects.toBe(error);
  });
});
