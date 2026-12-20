import React from "react";
import PropTypes from "prop-types";
import { cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { datasetVersionsKey, useDatasetVersions } from "../dataset-versions";
import { versionedQueryOptions } from "src/sections/develop-detail/DataTab/Versions/versionedSource";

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

const versions = Array.from({ length: 101 }, (_, i) => ({
  id: `v${101 - i}`,
  number: 101 - i,
  is_latest: i === 0,
}));
const historicalTable = {
  data: { result: { table: [{ id: "old-row", text: "original" }] } },
};
let client;
function Wrapper({ children }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
Wrapper.propTypes = { children: PropTypes.node.isRequired };
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  window.history.replaceState({}, "", "/?version=1");
  get.mockReset().mockImplementation(async (url, config) => {
    if (url === "/datasets/ds-a/versions/v1/table/") return historicalTable;
    if (url !== "/datasets/ds-a/versions/")
      throw new Error(`Unexpected read: ${url}`);
    const offset = config?.params?.offset ?? 0;
    const limit = config?.params?.limit ?? 100;
    return {
      data: {
        result: {
          dataset_id: "ds-a",
          versions: versions.slice(offset, offset + limit),
          offset,
          limit,
          has_more: offset + limit < versions.length,
        },
      },
    };
  });
});
afterEach(() => {
  cleanup();
  client.clear();
  window.history.replaceState({}, "", "/");
});

it("reads every history page in newest-first order", async () => {
  const { result } = renderHook(() => useDatasetVersions("ds-a"), {
    wrapper: Wrapper,
  });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(result.current.data).toEqual(versions);
  expect(get).toHaveBeenCalledTimes(2);
  expect(get.mock.calls[1]).toEqual([
    "/datasets/ds-a/versions/",
    { params: { offset: 100, limit: 100 } },
  ]);
});

it("continues from the last returned entry after a short history page", async () => {
  get.mockResolvedValueOnce({
    data: {
      result: {
        versions: versions.slice(0, 1),
        offset: 0,
        limit: 100,
        has_more: true,
      },
    },
  });
  const { result } = renderHook(() => useDatasetVersions("ds-a"), {
    wrapper: Wrapper,
  });
  await waitFor(() => expect(result.current.isSuccess).toBe(true));
  expect(get.mock.calls.map(([, { params }]) => params.offset)).toEqual([0, 1]);
  expect(result.current.data).toEqual(versions);
});

it("resolves a cold historical URL beyond the first page without reading live rows", async () => {
  const options = versionedQueryOptions(client, "ds-a", 0, [], [], "");
  const result = await options.queryFn();
  expect(result).toEqual(historicalTable);
  expect(get.mock.calls.map(([url]) => url)).toEqual([
    "/datasets/ds-a/versions/",
    "/datasets/ds-a/versions/",
    "/datasets/ds-a/versions/v1/table/",
  ]);
});

it.each([
  ["failed", null],
  [
    "malformed result",
    { versions: null, offset: 100, limit: 100, has_more: false },
  ],
  [
    "nonadvancing offset",
    { versions: versions.slice(100), offset: 0, limit: 100, has_more: true },
  ],
  [
    "empty continuation",
    { versions: [], offset: 100, limit: 100, has_more: true },
  ],
  [
    "repeated versions",
    {
      versions: versions.slice(0, 100),
      offset: 100,
      limit: 100,
      has_more: true,
    },
  ],
])(
  "rejects a %s second page without caching partial history or reading rows",
  async (_label, page) => {
    const first = {
      data: {
        result: {
          versions: versions.slice(0, 100),
          offset: 0,
          limit: 100,
          has_more: true,
        },
      },
    };
    get.mockReset().mockResolvedValueOnce(first);
    if (page) get.mockResolvedValue({ data: { result: page } });
    else get.mockRejectedValue(new Error("Second page unavailable"));

    await expect(
      versionedQueryOptions(client, "ds-a", 0, [], [], "").queryFn(),
    ).rejects.toThrow();
    expect(client.getQueryData(datasetVersionsKey("ds-a"))).toBeUndefined();
    expect(get.mock.calls.map(([url]) => url)).toEqual([
      "/datasets/ds-a/versions/",
      "/datasets/ds-a/versions/",
    ]);
  },
);
