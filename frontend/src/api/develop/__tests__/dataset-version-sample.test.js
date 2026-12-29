import { beforeEach, describe, expect, it, vi } from "vitest";

const get = vi.hoisted(() => vi.fn());
vi.mock("@tanstack/react-query", () => ({
  useQuery: (options) => options,
  useMutation: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: {
    develop: {
      versions: {
        table: (datasetId, versionId) =>
          `/model-hub/datasets/${datasetId}/versions/${versionId}/table/`,
      },
    },
  },
}));
vi.mock("src/launch/absentPathGuard", () => ({ absentTemplateOf: vi.fn() }));
vi.mock("src/launch/launchSwitch", () => ({
  SHOW_UNRELEASED_PARTS: true,
  isLaunchBuild: () => true,
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/versionedSource", () => ({
  tableRequestFor: ({ params }) => ({ url: "/live-table/", params }),
}));
vi.mock("src/sections/develop-detail/Experiment/useCreateAdmission", () => ({
  useCreateAdmission: vi.fn(),
}));
vi.mock("src/sections/develop-detail/Experiment/datasetVersionChoice", () => ({
  VERSION_LIST_LIMIT: 100,
}));

import { useExperimentSampleTable } from "../experiment-create";

beforeEach(() => {
  get.mockReset();
});

const savedUrl = "/model-hub/datasets/dataset/versions/version/table/";

describe("saved experiment samples", () => {
  it("reads frozen columns, values, and split counts in a single request", async () => {
    const response = {
      data: {
        result: {
          column_config: [{ id: "column", name: "Saved name", role: null }],
          table: [
            {
              row_id: "deleted-live-row",
              version_item_id: "saved-item",
              column: { cell_value: "Saved" },
            },
          ],
          metadata: { total_rows: 1, dataset_name: "Dataset" },
        },
      },
    };
    get.mockResolvedValue(response);
    const query = useExperimentSampleTable({
      datasetId: "dataset",
      versionId: "version",
      historical: true,
      splitIds: ["split"],
    });
    expect(await query.queryFn()).toBe(response);
    expect(get).toHaveBeenCalledTimes(1);
    expect(get.mock.calls[0][0]).toBe(savedUrl);
    expect(get.mock.calls[0][1].params.compare).toBe("none");
    expect(JSON.parse(get.mock.calls[0][1].params.filters)).toEqual([
      {
        column_id: "system:splits",
        filter_config: {
          filter_type: "categorical",
          filter_op: "in",
          filter_value: ["split"],
        },
      },
    ]);
    expect(query.select(response)).toEqual({
      columns: [{ id: "column", name: "Saved name", role: null }],
      rows: [
        {
          row_id: "deleted-live-row",
          version_item_id: "saved-item",
          column: { cell_value: "Saved" },
        },
      ],
      total: 1,
      expected: null,
      datasetName: "Dataset",
    });
  });

  it("never falls back to live rows when a saved snapshot is unavailable", async () => {
    const error = new Error("Dataset version has no row snapshot");
    get.mockRejectedValue(error);
    const query = useExperimentSampleTable({
      datasetId: "dataset",
      versionId: "version",
      historical: true,
    });
    await expect(query.queryFn()).rejects.toBe(error);
    expect(get).toHaveBeenCalledTimes(1);
    expect(get.mock.calls[0][0]).toBe(savedUrl);
  });

  it("leaves current-row samples on the live table", async () => {
    get.mockResolvedValue({ data: { result: {} } });
    const query = useExperimentSampleTable({
      datasetId: "dataset",
      isLatest: true,
    });
    await query.queryFn();
    expect(get.mock.calls[0][0]).toBe("/live-table/");
    expect(get.mock.calls[0][1].params).toEqual({
      filters: "[]",
      page_size: 50,
      current_page_index: 0,
    });
  });
});
