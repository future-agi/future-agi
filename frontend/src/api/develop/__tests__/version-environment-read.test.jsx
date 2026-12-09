import React from "react";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { useSaveDatasetVersion } from "../dataset-versions";
import { useDatasetEnvironment } from "src/sections/develop-detail/DataTab/DatapointDrawerV2/itemHooks";

const state = vi.hoisted(() => ({
  saved: null,
  ops: [],
  post: vi.fn(),
  get: vi.fn(),
}));
vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => state.get(...args),
    post: (...args) => state.post(...args),
  },
  endpoints: { develop: { versions: { list: (id) => `/versions/${id}/` } } },
}));
vi.mock("src/api/develop/row-view", () => ({
  rowViewKeys: { all: (id) => ["develop", "row-view", id] },
}));
vi.mock("src/sections/develop/realBackendCaps", () => ({
  datasetCaps: () => ({ saveVersion: true }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  useDevelopDatasetList: () =>
    useQuery({
      queryKey: ["develop", "dataset-name-list"],
      queryFn: () => state.get(),
      select: (res) =>
        res.data.result.datasets.map((d) => ({
          ...d,
          datasetId: d.dataset_id,
        })),
    }),
}));
vi.mock("src/sections/develop-detail/DataTab/Versions/changeSetStore", () => ({
  METADATA_COLUMN: "metadata",
  useChangeSet: () => ({ ops: state.ops }),
}));

let client;
function Wrapper({ children }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
Wrapper.propTypes = { children: PropTypes.node.isRequired };
beforeEach(() => {
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  state.saved = { image: "sandbox:1" };
  state.ops = [{ op: "set_environment", image: "sandbox:2" }];
  state.get.mockReset().mockImplementation(async () => ({
    data: {
      result: {
        datasets: [
          {
            dataset_id: "dataset-1",
            name: "Tasks",
            environment: state.saved,
          },
        ],
      },
    },
  }));
  state.post.mockReset().mockImplementation(async (_url, body) => {
    state.saved = { image: body.operations[0].image };
    return { data: { result: { version: { id: "v2" }, row_id_map: {} } } };
  });
});
afterEach(() => client.clear());

it("refreshes the environment reader after Save and clearing pending operations", async () => {
  const { result, rerender } = renderHook(
    () => ({
      read: useDatasetEnvironment("dataset-1"),
      save: useSaveDatasetVersion("dataset-1"),
    }),
    { wrapper: Wrapper },
  );
  await waitFor(() =>
    expect(result.current.read.saved).toEqual({ image: "sandbox:1" }),
  );
  expect(result.current.read.environment).toEqual({ image: "sandbox:2" });
  await act(async () => {
    await result.current.save.mutateAsync({
      base_version_id: "v1",
      operations: state.ops,
    });
    state.ops = [];
  });
  rerender();
  await waitFor(() =>
    expect(result.current.read.saved).toEqual({ image: "sandbox:2" }),
  );
  expect(result.current.read.pendingOp).toBeNull();
  expect(result.current.read.environment).toEqual({ image: "sandbox:2" });
  expect(state.get).toHaveBeenCalledTimes(2);
});
