import { beforeEach, expect, it, vi } from "vitest";

const get = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: {
    develop: {
      getDatasetDetail: (id) => `/model-hub/develops/${id}/get-dataset-table/`,
      versions: {
        table: (id, version) =>
          `/model-hub/datasets/${id}/versions/${version}/table/`,
      },
    },
  },
}));

import { pathFilterEntry } from "src/sections/common/Values/valueActions";
import { tableRequestFor } from "src/sections/develop-detail/DataTab/Versions/versionedSource";

import {
  countDatasetRows,
  datasetRecords,
  defaultMessageRoles,
  fetchDatasetRows,
} from "../datasetExport";

beforeEach(() => {
  get.mockReset();
});

it("exports frozen input, expected and metadata roles after live roles change", async () => {
  const columns = [
    { id: "question", name: "Question", role: "input" },
    { id: "answer", name: "Answer", role: "expected" },
    { id: "category", name: "Category", role: "metadata" },
  ].map((column) => ({ ...column, data_type: "text", origin_type: "OTHERS" }));
  const liveColumns = columns.map((column) => ({
    ...column,
    name: "Changed live name",
    role: null,
  }));
  const savedUrl = "/model-hub/datasets/dataset/versions/saved/table/";
  get.mockImplementation(async (url) => ({
    data: {
      status: true,
      result:
        url === savedUrl
          ? {
              column_config: columns,
              table: [
                {
                  row_id: "row",
                  version_item_id: "saved-item",
                  order: 0,
                  question: { cell_value: "Saved question" },
                  answer: { cell_value: "Saved answer" },
                  category: { cell_value: "Saved category" },
                  row_meta: { split_ids: [] },
                },
              ],
              metadata: { total_rows: 1, has_more: false },
            }
          : { column_config: liveColumns },
    },
  }));
  const saved = await fetchDatasetRows({
    datasetId: "dataset",
    version: { id: "saved", number: 1 },
    isLatest: false,
  });
  expect(get).toHaveBeenCalledTimes(1);
  expect(get.mock.calls[0][0]).toBe(savedUrl);
  expect(saved.columns).toEqual(columns);
  expect(datasetRecords(saved).records).toEqual([
    {
      row_id: "row",
      row: 1,
      splits: [],
      input: { Question: "Saved question" },
      expected: { Answer: "Saved answer" },
      metadata: { Category: "Saved category" },
    },
  ]);
  expect(defaultMessageRoles(saved.columns, saved.rows)).toEqual({
    user: "question",
    assistant: "answer",
    turns: null,
    toolCalls: null,
  });
});

it("exports and counts saved pages without comparing a later arbitrary version", async () => {
  const options = {
    datasetId: "dataset",
    version: { id: "saved", number: 1 },
    isLatest: false,
  };
  get.mockImplementation(async (_url, { params }) => {
    if (params.compare !== "none") {
      throw new Error("Comparison version has no row snapshot");
    }
    return {
      data: {
        status: true,
        result: {
          column_config: [{ id: "column", role: "input" }],
          table: [{ row_id: `saved-${params.current_page_index}` }],
          metadata: {
            total_rows: 2,
            has_more: params.page_size !== 1 && params.current_page_index === 0,
          },
        },
      },
    };
  });
  expect((await fetchDatasetRows(options)).rows).toEqual([
    { row_id: "saved-0" },
    { row_id: "saved-1" },
  ]);
  expect(await countDatasetRows(options)).toBe(2);
  expect(get.mock.calls).toEqual([
    [
      "/model-hub/datasets/dataset/versions/saved/table/",
      {
        params: {
          filters: "[]",
          current_page_index: 0,
          page_size: 500,
          compare: "none",
        },
      },
    ],
    [
      "/model-hub/datasets/dataset/versions/saved/table/",
      {
        params: {
          filters: "[]",
          current_page_index: 1,
          page_size: 500,
          compare: "none",
        },
      },
    ],
    [
      "/model-hub/datasets/dataset/versions/saved/table/",
      {
        params: {
          filters: "[]",
          current_page_index: 0,
          page_size: 1,
          compare: "none",
        },
      },
    ],
  ]);
});

it.each([
  ["customer.tier", "equals", "enterprise", ["match"]],
  ["items[*].name", "contains", ["beta"], ["match"]],
  ["customer.absent", "equals", "enterprise", []],
])(
  "retains the saved %s predicate in grid and export requests",
  async (path, op, wanted, ids) => {
    const columnId = "11111111-1111-4111-8111-111111111111";
    const action = pathFilterEntry(columnId, path, wanted);
    const filters = [
      {
        column_id: action.columnId,
        filter_config: {
          filter_type: Array.isArray(wanted) ? "array" : "text",
          filter_op: op,
          filter_value: wanted,
        },
      },
    ];
    const params = { filters: JSON.stringify(filters), page_size: 500 };
    const request = tableRequestFor({
      datasetId: "dataset",
      versionNumber: 1,
      versionId: "saved",
      params,
    });
    expect(request).toEqual({
      url: "/model-hub/datasets/dataset/versions/saved/table/",
      params,
      asOf: true,
    });
    get.mockResolvedValue({
      data: {
        status: true,
        result: {
          column_config: [{ id: columnId, data_type: "json", role: null }],
          table: ids.map((row_id) => ({ row_id })),
          metadata: { total_rows: ids.length, has_more: false },
        },
      },
    });
    const saved = await fetchDatasetRows({
      datasetId: "dataset",
      version: { id: "saved", number: 1 },
      isLatest: false,
      filters,
    });
    expect(saved.rows.map((row) => row.row_id)).toEqual(ids);
    expect(get).toHaveBeenCalledTimes(1);
    expect(get).toHaveBeenCalledWith(request.url, {
      params: {
        filters: JSON.stringify(filters),
        current_page_index: 0,
        page_size: 500,
        compare: "none",
      },
    });
  },
);

it("does not replace a refused saved nested path with live or unfiltered rows", async () => {
  const filters = [
    {
      column_id: "column::items[-1]",
      filter_config: {
        filter_type: "text",
        filter_op: "equals",
        filter_value: "x",
      },
    },
  ];
  const refusal = { statusCode: 400, result: "Malformed nested dataset path." };
  get.mockRejectedValue(refusal);
  await expect(
    fetchDatasetRows({
      datasetId: "dataset",
      version: { id: "saved", number: 1 },
      isLatest: false,
      filters,
    }),
  ).rejects.toBe(refusal);
  expect(get).toHaveBeenCalledTimes(1);
  expect(get).toHaveBeenCalledWith(
    "/model-hub/datasets/dataset/versions/saved/table/",
    {
      params: {
        filters: JSON.stringify(filters),
        current_page_index: 0,
        page_size: 500,
        compare: "none",
      },
    },
  );
});
