// A saved version holds data columns only: its table answers 400 to Failed only.
// So nothing in the toolbar turns the filter on over saved rows, and a filter
// that is on already can still be turned off there.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { Route, Routes } from "react-router-dom";
import {
  act,
  cleanup,
  fireEvent,
  renderWithRouter,
  screen,
} from "src/utils/test-utils";
import { useCommandStore } from "src/sections/common/CommandPalette/commandRegistry";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import {
  getDataGridFilters,
  useDataGridViewStore,
} from "../../DataTab/DataGrid/useDataGridView";
import { useAsOfViewStore } from "../../DataTab/Versions/versionedSource";

const h = vi.hoisted(() => ({ Null: () => null, noop: () => {} }));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({ gridApi: { current: null } }),
}));
// The first page of the latest rows, with the counts of dataset_grid_rows.py.
vi.mock("src/api/develop/develop-detail", () => ({
  getDatasetQueryOptions: (id) => ({
    queryKey: ["failed-only-saved-rows", id],
    queryFn: () => Promise.resolve({}),
    enabled: false,
    initialData: {
      data: {
        result: {
          table: [{ row_id: "row-a" }],
          metadata: {
            total_rows: 9,
            counts: {
              failed_rows: 3,
              failed_by_eval: [{ column_id: "e1", name: "Polite", count: 3 }],
              status: {},
              tags: {},
            },
          },
        },
      },
    },
  }),
}));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, h.noop],
}));
vi.mock("../../DataTab/DataGrid/useDataGridLayout", () => ({
  default: () => ({ prefs: {}, openMenu: h.noop }),
}));
vi.mock("src/sections/common/ux/useShortcuts", () => ({ default: h.noop }));
vi.mock("src/utils/Mixpanel/mixpanel", () => ({ trackEvent: h.noop }));
vi.mock("src/components/iconify/iconify", () => ({ default: h.Null }));
vi.mock("src/components/svg-color/svg-color", () => ({ default: h.Null }));
vi.mock("../../DataTab/Versions/useVersionUrl", () => ({
  default: () => ({ toggleHistory: h.noop }),
}));
vi.mock("../../DataTab/DatapointDrawerV2/useRowViewUrl", () => ({
  default: () => ({ openRow: h.noop }),
}));
vi.mock("../../DataTab/Splits/SplitFilterButton", () => ({ default: h.Null }));
vi.mock("../../DataTab/DataGrid/GoToRowPopover", () => ({ default: h.Null }));
vi.mock("../../DataTab/DataGrid/CellPeekPopover", () => ({ default: h.Null }));

import DevelopBarLeftSection from "../DevelopBarLeftSection";

const DATASET = "dataset-a";
let client;
const open = (query = "") =>
  renderWithRouter(
    <QueryClientProvider client={client}>
      <Routes>
        <Route path="/develop/:dataset" element={<DevelopBarLeftSection />} />
      </Routes>
    </QueryClientProvider>,
    { route: `/develop/${DATASET}${query}` },
  );
const chip = () => screen.queryByRole("button", { name: /^Failed only/ });
const failedCommand = () =>
  useCommandStore
    .getState()
    .sources["dataset-grid"].find(({ id }) => id === "grid.failed")
    .when();

beforeEach(() => {
  setLaunchOverrideForTest({
    launch: true,
    showUnreleased: false,
    madeReal: madeRealSurfaceIds(),
  });
  client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  useDataGridViewStore.setState({ views: {} });
  useAsOfViewStore.setState({ views: {} });
});
afterEach(() => {
  cleanup();
  client.clear();
  useCommandStore.setState({ sources: {} });
  useDataGridViewStore.setState({ views: {} });
  useAsOfViewStore.setState({ views: {} });
  setLaunchOverrideForTest(null);
  window.history.replaceState(null, "", "/");
});

describe("Failed only in the toolbar", () => {
  it("narrows the latest rows", () => {
    open();
    expect(failedCommand()).toBe(true);
    fireEvent.click(chip());
    expect(getDataGridFilters(DATASET).map((f) => f.column_id)).toEqual([
      "system:row_failed",
    ]);
  });

  it("is not offered over the rows a version saved", () => {
    open("?version=5");
    expect(chip()).toBeNull();
    expect(failedCommand()).toBe(false);
  });

  it("is not offered over the rows added since a version", () => {
    open();
    act(() => useAsOfViewStore.getState().setView(DATASET, { addedSince: 5 }));
    expect(chip()).toBeNull();
    expect(failedCommand()).toBe(false);
    act(() =>
      useAsOfViewStore.getState().setView(DATASET, { addedSince: null }),
    );
    expect(chip()).toBeInTheDocument();
  });

  it("can still be turned off there", () => {
    useDataGridViewStore.getState().patch(DATASET, { failedOnly: true });
    open("?version=5&failed=1");
    expect(chip()).toHaveAttribute("aria-pressed", "true");
    fireEvent.click(chip());
    expect(getDataGridFilters(DATASET)).toEqual([]);
    expect(chip()).toBeNull();
  });
});
