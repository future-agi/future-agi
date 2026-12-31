// Deleting the selected rows of a scenario: exactly the rows its grid shows.
// The grid reads the same column filters and search as the dataset page, and
// the server applies none of them to `selected_all_rows`.
import React from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { palette } from "src/theme/palette";
import { endpoints } from "src/utils/axios";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  remove: vi.fn(),
  refresh: vi.fn(),
  snack: vi.fn(),
  gridApi: { current: null },
  role: "Owner",
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: {
    get: (...args) => h.get(...args),
    delete: (...args) => h.remove(...args),
  },
}));
vi.mock("src/sections/develop-detail/Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    gridApi: h.gridApi,
    refreshGrid: h.refresh,
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: h.role }),
}));
vi.mock("src/utils/Mixpanel", () => ({
  trackEvent: () => {},
  Events: {},
  PropertyName: {},
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => h.snack(...args),
}));

import {
  useDevelopFilterStore,
  useDevelopSearchStore,
  useDevelopSelectedRowsStore,
} from "src/sections/develop-detail/states";
import { getDataSource } from "src/sections/develop-detail/DataTab/DevelopDataV2";
import { describeShownRows } from "src/sections/develop-detail/DataTab/DataGrid/shownRows";
import { useAsOfViewStore } from "src/sections/develop-detail/DataTab/Versions/versionedSource";
import ScenarioDetailSelectionView from "../ScenarioDetailSelectionView";

const DATASET = "scenario-dataset";
const theme = createTheme({ palette: palette("light") });

const gridRead = (total) => {
  const { key } = describeShownRows(DATASET, { versioned: false });
  h.gridApi.current = {
    getGridOption: () => ({
      totalRowCount: total,
      filteredRowCount: total,
      shownKey: key,
    }),
    getRowNode: (id) => ({ data: { row_id: id } }),
    deselectAll: vi.fn(),
  };
};
const mount = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={["/scenarios/s1"]}>
          <Routes>
            <Route
              path="/scenarios/:scenarioId"
              element={<ScenarioDetailSelectionView dataset={DATASET} />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
const select = (selectAll, toggledNodes = []) =>
  useDevelopSelectedRowsStore.setState({ selectAll, toggledNodes });
const selected = () => {
  const { selectAll, toggledNodes } = useDevelopSelectedRowsStore.getState();
  return { selectAll, toggledNodes };
};
const ask = () => {
  fireEvent.click(screen.getByRole("button", { name: "Delete" }));
  return screen.getByRole("dialog");
};
const yes = (dialog) =>
  fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
const sentBody = () => {
  expect(h.remove).toHaveBeenCalledTimes(1);
  const [url, { data }] = h.remove.mock.calls[0];
  expect(url).toBe(endpoints.develop.deleteDatasetRow(DATASET));
  return data;
};
const filterByName = () =>
  useDevelopFilterStore.getState().setFilters([
    {
      id: "f1",
      columnId: "c1",
      filterConfig: {
        filterType: "text",
        filterOp: "equals",
        filterValue: "refund",
      },
    },
  ]);

beforeEach(() => {
  vi.clearAllMocks();
  h.role = "Owner";
  // DeleteRowView deletes the confirmed number, or refuses.
  h.remove.mockImplementation(async (_url, { data }) => ({
    data: {
      status: true,
      result: "Row deleted successfully",
      deleted_rows: data.confirmed_count,
    },
  }));
});
afterEach(() => {
  cleanup();
  useDevelopFilterStore.getState().resetFilters();
  useDevelopSearchStore.setState({ search: "" });
  useAsOfViewStore.setState({ views: {} });
  select(false);
});

describe("deleting the selected rows of a scenario", () => {
  it("sends every row only when nothing narrows the grid", async () => {
    gridRead(40);
    select(true, ["r7"]);
    mount();
    const dialog = ask();
    expect(dialog).toHaveTextContent("delete the selected 39 rows?");
    yes(dialog);
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    expect(sentBody()).toEqual({
      row_ids: ["r7"],
      selected_all_rows: true,
      confirmed_count: 39,
    });
    expect(h.snack).toHaveBeenCalledExactlyOnceWith("39 rows deleted", {
      variant: "success",
    });
    expect(selected()).toEqual({ selectAll: false, toggledNodes: [] });
    expect(h.refresh).toHaveBeenCalled();
  });

  it("sends the filter and the search that narrow the grid", async () => {
    filterByName();
    useDevelopSearchStore.setState({ search: "card" });
    gridRead(3);
    select(true, ["r7"]);
    mount();
    yes(ask());
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    expect(sentBody()).toEqual({
      row_ids: [],
      selected_all_rows: false,
      selection: {
        filters: [
          {
            column_id: "c1",
            filter_config: expect.objectContaining({
              filter_type: "text",
              filter_op: "equals",
              filter_value: "refund",
            }),
          },
        ],
        search: { key: "card", type: ["text", "image", "audio"] },
        exclude_row_ids: ["r7"],
      },
      confirmed_count: 2,
    });
  });

  it("goes by what the scenario grid's own read counted", async () => {
    filterByName();
    let context;
    h.gridApi.current = {
      getColumnState: () => [],
      setGridOption: (_name, value) => {
        context = value;
      },
      getGridOption: () => context,
      deselectAll: vi.fn(),
    };
    h.get.mockResolvedValue({
      data: {
        status: true,
        result: {
          table: ["r1", "r2"].map((row_id, order) => ({ row_id, order })),
          column_config: [],
          metadata: { total_rows: 2, total_pages: 1, error_messages: [] },
        },
      },
    });
    const noop = () => {};
    // As ScenarioDatasetView's grid: not versioned.
    const source = getDataSource(new QueryClient(), DATASET, noop, noop, noop, {
      current: null,
    });
    await new Promise((resolve, reject) => {
      source.getRows({
        api: h.gridApi.current,
        request: { startRow: 0, sortModel: [] },
        success: resolve,
        fail: () => reject(new Error("The grid read failed")),
      });
    });
    source.destroy();
    select(true);
    mount();
    const dialog = ask();
    expect(dialog).toHaveTextContent("delete the selected 2 rows?");
    yes(dialog);
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    expect(sentBody()).toMatchObject({
      selected_all_rows: false,
      selection: { filters: [{ column_id: "c1" }] },
      confirmed_count: 2,
    });
  });

  it("names rows ticked one by one", async () => {
    filterByName();
    gridRead(3);
    select(false, ["r1", "r2"]);
    mount();
    yes(ask());
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    expect(sentBody()).toEqual({
      row_ids: ["r1", "r2"],
      selected_all_rows: false,
      confirmed_count: 2,
    });
  });

  it("ignores the dataset page's version view, as its grid does", async () => {
    useAsOfViewStore.getState().setView(DATASET, { addedSince: 5 });
    gridRead(4);
    select(true);
    mount();
    yes(ask());
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    expect(sentBody()).toMatchObject({
      selected_all_rows: true,
      confirmed_count: 4,
    });
  });

  it("does nothing while the grid still shows the rows of another filter", async () => {
    gridRead(40);
    select(true);
    mount();
    act(filterByName);
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(h.snack).toHaveBeenCalledExactlyOnceWith(
      "The rows are still loading. Try again in a moment.",
      { variant: "error" },
    );
    expect(h.remove).not.toHaveBeenCalled();
  });

  it("does nothing when the filter changes while the confirm is open", async () => {
    filterByName();
    gridRead(3);
    select(true);
    mount();
    const dialog = ask();
    act(() => useDevelopFilterStore.getState().resetFilters());
    yes(dialog);
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    expect(h.remove).not.toHaveBeenCalled();
    expect(selected()).toEqual({ selectAll: false, toggledNodes: [] });
  });

  it("says why the server refused", async () => {
    const sentence =
      "You confirmed 40 rows, but this would delete 900 rows. Nothing was deleted. Check the rows and try again.";
    h.remove.mockRejectedValue({ statusCode: 409, result: sentence });
    gridRead(40);
    select(true);
    mount();
    yes(ask());
    await waitFor(() =>
      expect(h.snack).toHaveBeenCalledExactlyOnceWith(sentence, {
        variant: "error",
      }),
    );
    expect(selected()).toEqual({ selectAll: false, toggledNodes: [] });
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
  });

  it("is off for a viewer", () => {
    h.role = "Viewer";
    gridRead(4);
    select(false, ["r1"]);
    mount();
    expect(screen.getByRole("button", { name: "Delete" })).toBeDisabled();
  });
});
