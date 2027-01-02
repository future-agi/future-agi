// A saved version answers fewer filters than the latest rows do
// (dataset_version_filters.py): data columns, paths inside them, five
// `system:*` keys and the scalar operators. Everything else was sent as it was
// and the whole read came back 400.
import React from "react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient } from "@tanstack/react-query";
import { act, renderHook } from "@testing-library/react";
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
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));

import { notify } from "src/sections/common/ux/toast";
import {
  countDatasetRows,
  fetchDatasetRows,
} from "src/sections/common/export/datasetExport";
import { useDevelopFilterStore } from "../../../states";
import { describeShownRows } from "../../DataGrid/shownRows";
import {
  clearDataGridFilters,
  clearNonSnapshotFilters,
  getDataGridView,
  useDataGridViewStore,
} from "../../DataGrid/useDataGridView";
import {
  SNAPSHOT_SYSTEM_KEYS,
  isSnapshotFilter,
  snapshotFilters,
} from "../snapshotFilters";
import useVersionUrl from "../useVersionUrl";
import {
  tableRequestFor,
  useAsOfViewStore,
  versionedQueryOptions,
} from "../versionedSource";

const DATASET = "ds-a";
const V1_TABLE = `/datasets/${DATASET}/versions/id-1/table/`;
const COLUMNS = [
  { id: "question", origin_type: "OTHERS" },
  { id: "polite", origin_type: "evaluation" },
  { id: "polite-reason", origin_type: "evaluation_reason" },
  { id: "reply", origin_type: "run_prompt" },
];
const filter = (column_id, filter_op = "equals", filter_value = "x") => ({
  column_id,
  filter_config: { filter_type: "text", filter_op, filter_value },
});
const idsOf = (list) => list.map((f) => f.column_id);
const sentIds = (call) => idsOf(JSON.parse(call[1].params.filters));

beforeEach(() => {
  window.history.replaceState({}, "", "/");
  useAsOfViewStore.setState({ views: {} });
  clearDataGridFilters(DATASET);
  vi.clearAllMocks();
  get.mockImplementation(async (url) =>
    url === `/datasets/${DATASET}/versions/`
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
              column_config: [{ id: "question", role: "input" }],
              table: [{ row_id: "r1" }],
              metadata: { total_rows: 1, has_more: false },
            },
          },
        },
  );
});
afterEach(() => {
  window.history.replaceState({}, "", "/");
  useAsOfViewStore.setState({ views: {} });
  clearDataGridFilters(DATASET);
});

describe("the filters saved rows can answer", () => {
  it.each(SNAPSHOT_SYSTEM_KEYS)("keeps %s", (key) => {
    expect(isSnapshotFilter(filter(key, "in", ["a"]))).toBe(true);
  });

  it.each([
    "system:tags",
    "system:expression",
    "system:row_failed",
    "system:row_failed_in",
    "system:cell_error",
    "system:invalid",
    "system:assigned_to",
    "system:open_comments",
    "system:language",
  ])("drops %s", (key) => {
    expect(isSnapshotFilter(filter(key, "in", ["a"]))).toBe(false);
  });

  it.each([
    "equals",
    "not_equals",
    "in",
    "not_in",
    "contains",
    "not_contains",
    "starts_with",
    "ends_with",
    "greater_than",
    "greater_than_or_equal",
    "less_than",
    "less_than_or_equal",
    "between",
    "not_between",
    "is_null",
    "is_not_null",
  ])("keeps a data column's %s", (op) => {
    expect(isSnapshotFilter(filter("question", op))).toBe(true);
  });

  it.each(["regex", "not_regex", "", undefined])("drops operator %s", (op) => {
    expect(
      isSnapshotFilter({
        column_id: "question",
        filter_config: { filter_op: op },
      }),
    ).toBe(false);
  });

  it("drops generated columns and paths inside them, and keeps the rest", () => {
    expect(
      idsOf(
        snapshotFilters(
          [
            filter("question"),
            filter("question::customer.tier"),
            filter("polite"),
            filter("polite-reason"),
            filter("reply::choices[0]"),
            // Not in the latest columns: only the server can tell.
            filter("deleted-since"),
          ],
          COLUMNS,
        ),
      ),
    ).toEqual(["question", "question::customer.tier", "deleted-since"]);
  });
});

describe("reads of saved rows", () => {
  const MIXED = [
    filter("question"),
    filter("system:row_failed"),
    filter("system:splits", "in", ["s1"]),
    filter("question", "regex", "^a"),
  ];

  it("leaves the latest rows' filters alone", () => {
    const params = { filters: JSON.stringify(MIXED) };
    expect(tableRequestFor({ datasetId: DATASET, params }).params).toBe(params);
  });

  it("sends the grid's read without what the version can't answer", async () => {
    const client = new QueryClient();
    // The latest rows the grid read before the version was opened.
    client.setQueryData(["dataset-detail", DATASET, 0, [], [], ""], {
      data: { result: { column_config: COLUMNS } },
    });
    await versionedQueryOptions(
      client,
      DATASET,
      0,
      [...MIXED, filter("polite")],
      [],
      "",
      { view: { versionNumber: 1, compare: "since", change: null } },
    ).queryFn();
    const read = get.mock.calls.find(([url]) => url === V1_TABLE);
    expect(sentIds(read)).toEqual(["question", "system:splits"]);
    client.clear();
  });

  it("exports and counts an older version with the same filters", async () => {
    const args = {
      datasetId: DATASET,
      version: { id: "id-1", number: 1 },
      isLatest: false,
      filters: MIXED,
    };
    await fetchDatasetRows(args);
    await countDatasetRows(args);
    const reads = get.mock.calls.filter(([url]) => url === V1_TABLE);
    expect(reads).toHaveLength(2);
    reads.forEach((read) =>
      expect(sentIds(read)).toEqual(["question", "system:splits"]),
    );
  });

  it("describes the shown rows by the filters that apply to them", () => {
    useDataGridViewStore
      .getState()
      .patch(DATASET, { failedOnly: true, splitIds: ["s1"] });
    expect(idsOf(describeShownRows(DATASET).filters)).toEqual([
      "system:row_failed",
      "system:splits",
    ]);
    window.history.replaceState({}, "", "/?version=1");
    expect(idsOf(describeShownRows(DATASET).filters)).toEqual([
      "system:splits",
    ]);
  });
});

describe("filter state when a saved version opens", () => {
  const storeFilter = (columnId, filterOp = "equals") => ({
    id: columnId,
    columnId,
    filterConfig: { filterType: "text", filterOp, filterValue: "x" },
  });
  const columnFilters = () =>
    useDevelopFilterStore.getState().filters.map((f) => f.columnId);

  it("turns off only what the version can't answer, and says so", () => {
    useDevelopFilterStore
      .getState()
      .setFilters([storeFilter("question"), storeFilter("polite")]);
    useDataGridViewStore.getState().patch(DATASET, {
      failedOnly: true,
      failedEvalIds: ["polite"],
      tags: ["billing"],
      expression: "score > 1",
      collab: { key: "system:assigned_to", value: "me" },
      splitIds: ["s1"],
      statuses: ["draft"],
    });

    expect(clearNonSnapshotFilters(DATASET, COLUMNS)).toBe(true);

    expect(columnFilters()).toEqual(["question"]);
    expect(getDataGridView(DATASET)).toMatchObject({
      failedOnly: false,
      failedEvalIds: [],
      tags: [],
      expression: null,
      collab: null,
      splitIds: ["s1"],
      statuses: ["draft"],
    });
    expect(notify).toHaveBeenCalledTimes(1);
    // Nothing left to do: no second change, no second message.
    expect(clearNonSnapshotFilters(DATASET, COLUMNS)).toBe(false);
    expect(notify).toHaveBeenCalledTimes(1);
  });

  it("leaves a blank line in the filter panel when no filter is left", () => {
    useDevelopFilterStore.getState().setFilters([storeFilter("polite")]);
    clearNonSnapshotFilters(DATASET, COLUMNS);
    expect(columnFilters()).toEqual([""]);
  });

  it("viewVersion clears them for a past version, not for the latest", () => {
    const wrapper = ({ children }) => (
      <MemoryRouter initialEntries={[`/develop/${DATASET}`]}>
        <Routes>
          <Route path="/develop/:dataset" element={children} />
        </Routes>
      </MemoryRouter>
    );
    const { result } = renderHook(() => useVersionUrl(), { wrapper });
    const failedOnly = () => getDataGridView(DATASET).failedOnly;
    useDataGridViewStore.getState().patch(DATASET, { failedOnly: true });

    act(() => result.current.viewVersion(null));
    expect(failedOnly()).toBe(true);
    act(() => result.current.viewVersion(2, { latestNumber: 2 }));
    expect(failedOnly()).toBe(true);
    act(() => result.current.viewVersion(1, { latestNumber: 2 }));
    expect(failedOnly()).toBe(false);
  });
});
