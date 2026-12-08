import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { createRef } from "react";
import { expect, it, vi } from "vitest";
import { render, screen, userEvent } from "src/utils/test-utils";
import { DevelopDetailContext } from "../Context/DevelopDetailContext";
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

it("resizes the loaded rows and notifies the grid when a height is selected", async () => {
  const nodes = [{ setRowHeight: vi.fn() }, { setRowHeight: vi.fn() }];
  const api = {
    forEachNode: (visit) => nodes.forEach(visit),
    onRowHeightChanged: vi.fn(),
  };
  render(
    <QueryClientProvider client={new QueryClient()}>
      <DevelopDetailContext.Provider value={{ gridApi: { current: api } }}>
        <DevelopBarLeftSection resizerRef={createRef()} />
      </DevelopDetailContext.Provider>
    </QueryClientProvider>,
  );

  await userEvent.click(screen.getByRole("button", { name: "Column Size" }));
  await userEvent.click(screen.getByRole("button", { name: "Medium" }));

  for (const node of nodes) expect(node.setRowHeight).toHaveBeenCalledWith(140);
  expect(api.onRowHeightChanged).toHaveBeenCalledTimes(1);
});

const selectMediumHeight = async (gridApi) => {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <DevelopDetailContext.Provider value={{ gridApi }}>
        <DevelopBarLeftSection resizerRef={createRef()} />
      </DevelopDetailContext.Provider>
    </QueryClientProvider>,
  );

  await userEvent.click(screen.getByRole("button", { name: "Column Size" }));
  await userEvent.click(screen.getByRole("button", { name: "Medium" }));
};

it("ignores a height selection made before the grid has mounted", async () => {
  // The provider's ref holds nothing until the grid's first onGridReady.
  await expect(selectMediumHeight({ current: null })).resolves.toBeUndefined();
});

it("ignores a height selection made after the grid has unmounted", async () => {
  // After unmount the provider still holds the grid's destroyed API.
  const api = {
    isDestroyed: () => true,
    forEachNode: vi.fn(),
    onRowHeightChanged: vi.fn(),
  };

  await selectMediumHeight({ current: api });

  expect(api.forEachNode).not.toHaveBeenCalled();
  expect(api.onRowHeightChanged).not.toHaveBeenCalled();
});
