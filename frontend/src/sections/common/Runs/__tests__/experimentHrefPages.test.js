import { QueryClient } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";

const get = vi.hoisted(() => vi.fn());
vi.mock("src/utils/axios", () => ({
  default: { get },
  endpoints: {
    develop: {
      datasetRuns: { list: (id) => `/datasets/${id}/runs/` },
    },
  },
}));

import { datasetRunsKey, datasetRunsParams } from "src/api/develop/runs";
import { fetchDatasetRuns } from "../experimentHref";

const runs = ["r1", "r2", "r3"].map((id) => ({
  run_id: id,
  experiment_id: "e1",
}));

describe("fetchDatasetRuns with more than one page", () => {
  beforeEach(() => {
    get.mockReset();
    get.mockImplementation((url, { params }) => {
      const offset = params.offset ?? 0;
      const results = runs.slice(offset, offset + 2);
      const hasMore = offset + results.length < runs.length;
      return Promise.resolve({
        data: {
          status: true,
          result: {
            count: runs.length,
            offset,
            has_more: hasMore,
            next: hasMore ? offset + results.length : null,
            results,
          },
        },
      });
    });
  });

  it("returns and caches every run under the shared key", async () => {
    const queryClient = new QueryClient();

    await expect(fetchDatasetRuns(queryClient, "ds1")).resolves.toEqual(runs);

    const cached = queryClient.getQueryData([
      ...datasetRunsKey("ds1"),
      datasetRunsParams({ include: "metrics,config" }),
    ]);
    expect(cached.data.result.results).toEqual(runs);
  });
});
