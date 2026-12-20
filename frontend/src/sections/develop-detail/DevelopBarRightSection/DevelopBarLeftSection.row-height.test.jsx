import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRef } from "react";
import { expect, it, vi } from "vitest";
import { Route, Routes } from "react-router-dom";
import { fireEvent, renderWithRouter } from "src/utils/test-utils";
import { nextDensity } from "src/sections/common/ux/DensityMenu";
import { DevelopDetailContext } from "../Context/DevelopDetailContext";
import { useDataGridViewStore } from "../DataTab/DataGrid/useDataGridView";
import {
  DEFAULT_DENSITY,
  syncGridRowDensity,
} from "../DataTab/DataGrid/dataGridView";
import DevelopBarLeftSection from "./DevelopBarLeftSection";

vi.mock("src/api/develop/develop-detail", () => ({
  getDatasetQueryOptions: () => ({
    queryKey: ["dataset-detail"],
    enabled: false,
    initialData: { data: { result: { table: [{}, {}] } } },
  }),
  useGetColumns: () => [],
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/sections/common/ux/toast", () => ({ notify: vi.fn() }));

it("ignores row-height density sync on a destroyed grid", () => {
  const api = {
    isDestroyed: () => true,
    resetRowHeights: vi.fn(),
    refreshCells: vi.fn(),
  };
  expect(syncGridRowDensity(api)).toBe(false);
  expect(api.resetRowHeights).not.toHaveBeenCalled();
  expect(api.refreshCells).not.toHaveBeenCalled();
});

it("resizes loaded rows and cycles density cleanly via DevelopBarLeftSection", () => {
  useDataGridViewStore.setState({ views: {} });
  const api = {
    isDestroyed: () => false,
    resetRowHeights: vi.fn(),
    refreshCells: vi.fn(),
  };
  renderWithRouter(
    <QueryClientProvider client={new QueryClient()}>
      <Routes>
        <Route
          path="/develop/:dataset"
          element={
            <DevelopDetailContext.Provider value={{ gridApi: { current: api } }}>
              <DevelopBarLeftSection resizerRef={createRef()} />
            </DevelopDetailContext.Provider>
          }
        />
      </Routes>
    </QueryClientProvider>,
    { route: "/develop/d1" },
  );

  fireEvent.keyDown(document.body, { key: "d" });
  expect(useDataGridViewStore.getState().view("d1").density).toBe(
    nextDensity(DEFAULT_DENSITY),
  );
  expect(syncGridRowDensity(api)).toBe(true);
  expect(api.resetRowHeights).toHaveBeenCalledTimes(1);
  expect(api.refreshCells).toHaveBeenCalledWith({ force: true });
});
