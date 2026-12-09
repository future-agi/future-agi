import { QueryClient } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { versionedQueryOptions } from "../versionedSource";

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
vi.mock("src/api/develop/row-view", () => ({
  rowViewKeys: { all: (id) => [id] },
}));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  datasetCaps: () => ({ saveVersion: true }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  getDatasetQueryOptions: vi.fn(),
}));

let client;
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  window.history.replaceState({}, "", "/?version=4");
  get.mockReset();
});
afterEach(() => {
  client.clear();
  window.history.replaceState({}, "", "/");
});

it("rejects an unknown version without substituting the live table", async () => {
  get.mockImplementation(async (url) => {
    if (url === "/datasets/ds-a/versions/")
      return {
        data: {
          result: {
            versions: [{ id: "v6", number: 6, is_latest: true }],
            offset: 0,
            limit: 100,
            has_more: false,
          },
        },
      };
    return { data: { result: { table: [{ id: "live-row" }] } } };
  });
  const outcome = await versionedQueryOptions(client, "ds-a", 0, [], [], "")
    .queryFn()
    .then(
      () => "resolved",
      () => "rejected",
    );
  expect.soft(outcome).toBe("rejected");
  expect(get.mock.calls.map(([url]) => url)).toEqual([
    "/datasets/ds-a/versions/",
  ]);
});

it("propagates a failed history read without requesting a table", async () => {
  const error = new Error("Version history unavailable");
  get.mockRejectedValue(error);
  await expect(
    versionedQueryOptions(client, "ds-a", 0, [], [], "").queryFn(),
  ).rejects.toBe(error);
  expect(get.mock.calls.map(([url]) => url)).toEqual([
    "/datasets/ds-a/versions/",
  ]);
});
