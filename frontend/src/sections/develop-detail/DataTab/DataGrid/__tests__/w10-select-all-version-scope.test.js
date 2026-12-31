// "Select all" resolves the rows the grid shows: under "Rows added after vN"
// or a version's changes it reads the version table, never the whole dataset.
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const { get } = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: {
    develop: {
      getDatasetDetail: (id) => `/datasets/${id}/live/`,
      versions: {
        list: (id) => `/datasets/${id}/versions/`,
        table: (id, version) => `/datasets/${id}/versions/${version}/table/`,
      },
    },
  },
}));
vi.mock("../useDataGridView", () => ({
  getDataGridFilters: () => [],
  getDataGridSearch: () => "",
  getDataGridView: () => ({}),
}));

import { resolveSelectedRows } from "../selectionRows";
import { describeShownRows } from "../shownRows";
import { useAsOfViewStore } from "../../Versions/versionedSource";

const LIVE = "/datasets/ds-a/live/";
const LIST = "/datasets/ds-a/versions/";
const V1_TABLE = "/datasets/ds-a/versions/id-1/table/";
const LIVE_ROWS = ["old-1", "old-2", "added-1", "added-2"];

const answer = (ids, metadata = { has_more: false }) => ({
  data: { result: { table: ids.map((row_id) => ({ row_id })), metadata } },
});
const urls = () => get.mock.calls.map(([url]) => url);
// The grid has read the rows it shows now, `total` of them (getRows).
const selectAll = (toggledNodes = [], total = 2) => {
  const context = {
    totalRowCount: total,
    filteredRowCount: total,
    shownKey: describeShownRows("ds-a").key,
  };
  return resolveSelectedRows({
    datasetId: "ds-a",
    api: { getGridOption: () => context },
    selectAll: true,
    toggledNodes,
  });
};
const idsOf = (rows) => rows.map((r) => r.row_id);

beforeEach(() => {
  window.history.replaceState({}, "", "/");
  useAsOfViewStore.setState({ views: {} });
  get.mockReset();
  get.mockImplementation(async (url, { params }) => {
    if (url === LIST)
      return {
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
      };
    if (url === V1_TABLE)
      return params.change === "added"
        ? answer(["added-1", "added-2"])
        : answer(["old-1", "old-2"]);
    return answer(LIVE_ROWS);
  });
});

afterEach(() => {
  window.history.replaceState({}, "", "/");
  useAsOfViewStore.setState({ views: {} });
});

describe("select all under a version view", () => {
  it("resolves only the added rows under Rows added after v1", async () => {
    useAsOfViewStore.getState().setView("ds-a", { addedSince: 1 });

    expect(idsOf(await selectAll())).toEqual(["added-1", "added-2"]);
    expect(urls()).toEqual([LIST, V1_TABLE]);
    expect(get.mock.calls[1][1].params).toMatchObject({
      compare: "since",
      change: "added",
      current_page_index: 0,
    });
  });

  it("leaves out the unticked added rows", async () => {
    useAsOfViewStore.getState().setView("ds-a", { addedSince: 1 });

    expect(idsOf(await selectAll(["added-1"]))).toEqual(["added-2"]);
  });

  it("reads every page of the added rows, and the version list once", async () => {
    useAsOfViewStore.getState().setView("ds-a", { addedSince: 1 });
    const read = get.getMockImplementation();
    get.mockImplementation(async (url, config) => {
      if (url !== V1_TABLE) return read(url, config);
      return config.params.current_page_index === 0
        ? answer(["added-1"], { has_more: true, next_page_index: 1 })
        : answer(["added-2"]);
    });

    expect(idsOf(await selectAll())).toEqual(["added-1", "added-2"]);
    expect(urls()).toEqual([LIST, V1_TABLE, V1_TABLE]);
  });

  it("refuses, and never reads the live rows, when the view is cleared meanwhile", async () => {
    useAsOfViewStore.getState().setView("ds-a", { addedSince: 1 });
    const pending = selectAll();
    useAsOfViewStore.getState().setView("ds-a", { addedSince: null });

    await expect(pending).rejects.toThrow("The rows changed");
    expect(urls()).not.toContain(LIVE);
  });

  it("reads the version in the URL with its compare and change", async () => {
    window.history.replaceState({}, "", "/?version=1");
    expect(idsOf(await selectAll())).toEqual(["old-1", "old-2"]);

    get.mockClear();
    useAsOfViewStore
      .getState()
      .setView("ds-a", { compare: "in", change: "modified" });
    await selectAll();
    expect(urls()).toEqual([LIST, V1_TABLE]);
    expect(get.mock.calls[1][1].params).toMatchObject({
      compare: "in",
      change: "modified",
    });
  });

  it("rejects a version that is not in the history instead of reading live rows", async () => {
    window.history.replaceState({}, "", "/?version=9");

    await expect(selectAll()).rejects.toThrow("Version v9 is unavailable");
    expect(urls()).toEqual([LIST]);
  });

  it("reads the live table, and no history, on plain latest", async () => {
    expect(idsOf(await selectAll([], LIVE_ROWS.length))).toEqual(LIVE_ROWS);
    expect(urls()).toEqual([LIVE]);
  });
});
