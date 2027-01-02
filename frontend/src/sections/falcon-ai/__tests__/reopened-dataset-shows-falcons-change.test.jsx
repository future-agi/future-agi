// A dataset is looked at and left, Falcon adds a row on another page, and the
// dataset is opened again while its rows are still stored.
import React from "react";
import { expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, render } from "@testing-library/react";
import { getDataSource } from "src/sections/develop-detail/DataTab/DevelopDataV2";
import {
  announceToolDone,
  useRefreshShownData,
} from "../helpers/falconChanges";

const h = vi.hoisted(() => ({ get: vi.fn() }));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: h.get, post: vi.fn(), defaults: { headers: {} } },
}));

const Layout = () => {
  useRefreshShownData();
  return null;
};

const serverHas = (rows) =>
  h.get.mockResolvedValue({
    data: {
      result: {
        metadata: { total_rows: rows },
        column_config: [],
        table: Array.from({ length: rows }, (_, i) => ({ row_id: `r${i}` })),
      },
    },
  });

// The rows that the table of the dataset page shows, which is then left.
const look = async (client) => {
  const source = getDataSource(
    client,
    "ds-1",
    vi.fn(),
    vi.fn(),
    vi.fn(),
    { current: null },
    false,
  );
  const success = vi.fn();
  await source.getRows({
    api: {
      getEditingCells: () => [],
      isDestroyed: () => false,
      setGridOption: vi.fn(),
      getGridOption: () => ({}),
      showLoadingOverlay: vi.fn(),
      hideOverlay: vi.fn(),
      refreshServerSide: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
    },
    request: { startRow: 0, endRow: 30, sortModel: [] },
    success,
    fail: vi.fn(),
  });
  source.destroy();
  return success.mock.lastCall[0].rowData.length;
};

it("shows the new rows when the dataset is opened again", async () => {
  const client = new QueryClient();
  serverHas(6);
  expect(await look(client)).toBe(6);
  render(
    <QueryClientProvider client={client}>
      <Layout />
    </QueryClientProvider>,
  );
  const reads = h.get.mock.calls.length;

  serverHas(7);
  act(() => announceToolDone("add_dataset_rows"));
  await act(async () => {
    await new Promise((resolve) => {
      setTimeout(resolve, 1000);
    });
  });
  // Nobody looks at it now, so nothing is asked for.
  expect(h.get).toHaveBeenCalledTimes(reads);
  expect(await look(client)).toBe(7);
});
