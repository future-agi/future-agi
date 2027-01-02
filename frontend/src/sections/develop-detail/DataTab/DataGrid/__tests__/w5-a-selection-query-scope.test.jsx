import { withoutSurfaceClaim } from "src/launch/__fixtures__/withoutSurfaceClaim";
import React, { useEffect } from "react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  act,
  cleanup,
  fireEvent,
  render,
  renderHook,
  screen,
  within,
} from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { palette } from "src/theme/palette";
import { endpoints } from "src/utils/axios";
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { useChangeSetStore } from "../../Versions/changeSetStore";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import {
  datasetCaps,
  setRealBackendForTests,
} from "src/sections/develop/realBackendCaps";
import DevelopBarLeftSection from "../../../DevelopBarRightSection/DevelopBarLeftSection";
import DevelopDataSelectionActive from "../../../DevelopBarRightSection/DevelopDataSelectionActive";
import {
  useDevelopFilterStore,
  useDevelopSearchStore,
  useDevelopSelectedRowsStore,
} from "../../../states";
import { describeShownRows } from "../shownRows";
import { useDataGridViewStore } from "../useDataGridView";
import useDataToolbarView from "../useDataToolbarView";

// Keep the real Search rows input, hook, Zustand stores, selection actions,
// resolver and classic write adapters. Only unrelated UI and I/O are stubbed.
const h = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  remove: vi.fn(),
  refresh: vi.fn(),
  snack: vi.fn(),
  notify: vi.fn(),
  track: vi.fn(),
  gridRead: vi.fn(),
  gridApi: { current: null },
  noop: () => {},
  Null: () => null,
}));
vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: {
    get: (...args) => h.get(...args),
    post: (...args) => h.post(...args),
    delete: (...args) => h.remove(...args),
  },
}));
vi.mock("../../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    gridApi: h.gridApi,
    refreshGrid: h.refresh,
  }),
}));
vi.mock("src/api/develop/develop-detail", () => ({
  getDatasetQueryOptions: (id) => ({
    queryKey: ["w5-a-query-scope", id],
    queryFn: h.get,
    enabled: false,
    initialData: {
      data: {
        result: { table: [{ row_id: "alpha-1" }, { row_id: "alpha-2" }] },
      },
    },
  }),
}));
vi.mock("src/api/develop/dataset-versions", async (importOriginal) => ({
  ...(await importOriginal()),
  useAsOfVersion: () => ({ isAsOf: false, isLoading: false }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner", user: {} }),
}));
vi.mock("src/sections/common/Access/useDatasetAccess", () => ({
  default: () => ({
    can: { edit: true, download: true, run: true },
    reason: () => "",
  }),
}));
// Event and property names read as themselves, so a test can tell them apart.
vi.mock("src/utils/Mixpanel", () => {
  const names = new Proxy({}, { get: (_target, key) => key });
  return {
    trackEvent: (...args) => h.track(...args),
    Events: names,
    PropertyName: names,
  };
});
vi.mock("src/utils/Mixpanel/mixpanel", () => ({ trackEvent: h.noop }));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => h.snack(...args),
}));
vi.mock("src/components/iconify/iconify", () => ({ default: h.Null }));
vi.mock("src/components/svg-color/svg-color", () => ({ default: h.Null }));
vi.mock("src/sections/common/ux/toast", () => ({
  notify: (...args) => h.notify(...args),
}));
vi.mock("src/sections/common/ux/useShortcuts", () => ({ default: h.noop }));
vi.mock("src/sections/common/CommandPalette/commandRegistry", () => ({
  useRegisterCommands: h.noop,
}));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, h.noop],
}));
vi.mock("../useDataGridLayout", () => ({
  default: () => ({ openMenu: h.noop }),
}));
vi.mock("../../Versions/useVersionUrl", () => ({
  default: () => ({ toggleHistory: h.noop }),
}));
vi.mock("../../DatapointDrawerV2/useRowViewUrl", () => ({
  default: () => ({ openRow: h.noop }),
}));
vi.mock("../../Splits/SplitFilterButton", () => ({ default: h.Null }));
vi.mock("../ToolbarControls", () => ({ FailedOnlyChip: h.Null }));
vi.mock("../GoToRowPopover", () => ({ default: h.Null }));
vi.mock("../CellPeekPopover", () => ({ default: h.Null }));
vi.mock("src/sections/common/filters/ExpressionFilterButton", () => ({
  default: h.Null,
}));
vi.mock("../../DataMenuList/DataMenuList", () => ({ default: h.Null }));
vi.mock("../../Duplicate/DuplicateRowAction", () => ({ default: h.Null }));
vi.mock("../../Splits/AssignSplitsMenu", () => ({ default: h.Null }));
vi.mock("../../Versions/ArchiveRowsDialog", () => ({ default: h.Null }));
vi.mock("../../Versions/TagRowsDialog", () => ({ default: h.Null }));
vi.mock("../../Versions/RestoreRowsDialog", () => ({
  useRestoreRowsDialog: () => ({ open: h.noop }),
}));
vi.mock("../../Versions/PendingChangesGate", () => ({
  usePendingChangesGate: () => (_kind, proceed) => proceed(),
}));
vi.mock("src/sections/common/export/ExportDialog", () => ({
  DatasetExportDialog: h.Null,
}));
vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({
    default: h.Null,
  }),
);
vi.mock("src/sections/common/AddData/SyntheticMoreAction", () => ({
  default: h.Null,
}));
vi.mock("src/sections/common/AddData/GenerateRowsDialog", () => ({
  useGenerateRows: { getState: () => ({ open: h.noop }) },
}));

/* eslint-disable react/prop-types */
vi.mock("../../../Common/CustomDialog/CustomDialog", () => ({
  default: function ActionDialog({
    open,
    title,
    actionButton,
    onClickAction,
    children,
  }) {
    if (!open) return null;
    return (
      <div role="dialog" aria-label={title}>
        {children}
        <button type="button" onClick={onClickAction}>
          {actionButton}
        </button>
      </div>
    );
  },
}));
vi.mock("../../RunEvals/RunEvals", () => ({
  default: function EvalPicker({ gridRef, setIsData }) {
    useEffect(() => {
      gridRef.current = {
        api: {
          getSelectedRows: () => [
            { originType: "eval", field: "eval-column" },
            { originType: "run_prompt", field: "prompt-column" },
          ],
        },
      };
      setIsData(true);
    }, [gridRef, setIsData]);
    return null;
  },
}));
/* eslint-enable react/prop-types */

const DATASET = "query-scope-dataset";
const ROWS = {
  alpha: [{ row_id: "alpha-1" }, { row_id: "alpha-2" }],
  beta: [{ row_id: "beta-1" }, { row_id: "beta-2" }],
};
const emptySelection = () => ({ selectAll: false, toggledNodes: [] });
const selection = () => {
  const { selectAll, toggledNodes } = useDevelopSelectedRowsStore.getState();
  return { selectAll, toggledNodes };
};
const theme = createTheme({ palette: palette("light") });
let client;
let gridSelection;
let visibleSearch;
let finishGridRead;
let xhrOpen;
// The rows the grid's last answer was read for, as getRows leaves it.
let gridShownKey;
const gridAnswered = () => {
  gridShownKey = describeShownRows(DATASET).key;
};
// GetDatasetTableView's search, as the grid sends it.
const searched = (key) => ({ key, type: ["text", "image", "audio"] });

// The production host keeps Search rows present and mounts the bulk bar only
// while selected (DevelopDataRightSection). Do not invent action handlers here.
function SearchAndActions() {
  const { selectAll, toggledNodes } = useDevelopSelectedRowsStore();
  return (
    <>
      <DevelopBarLeftSection hideFilter />
      {(selectAll || toggledNodes.length > 0) && <DevelopDataSelectionActive />}
    </>
  );
}

function mountToolbar() {
  gridAnswered();
  return render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[`/develop/${DATASET}`]}>
          <Routes>
            <Route path="/develop/:dataset" element={<SearchAndActions />} />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
}

function selectAll(toggledNodes = []) {
  act(() => {
    gridSelection = { selectAll: true, toggledNodes: [...toggledNodes] };
    useDevelopSelectedRowsStore.setState(gridSelection);
  });
}

function openAction(name) {
  fireEvent.click(screen.getByRole("button", { name, exact: true }));
  return within(screen.getByRole("dialog")).getByRole("button", {
    name,
    exact: true,
  });
}

function expectNoWrites() {
  expect(h.remove).not.toHaveBeenCalled();
  expect(h.post).not.toHaveBeenCalled();
}

beforeEach(() => {
  vi.useFakeTimers();
  vi.clearAllMocks();
  setLaunchOverrideForTest({
    launch: true,
    experimentsBasic: true,
    madeReal: withoutSurfaceClaim("dataset.versions"),
  });
  setRealBackendForTests(true);
  useDevelopSearchStore.setState({ search: "alpha" });
  useDevelopSelectedRowsStore.setState(emptySelection());
  useDevelopFilterStore.getState().resetFilters();
  useDataGridViewStore.setState({ views: {} });
  gridSelection = emptySelection();
  visibleSearch = "alpha";
  finishGridRead = null;
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false, gcTime: Infinity },
      mutations: { retry: false, gcTime: Infinity },
    },
  });
  h.gridApi.current = {
    getServerSideSelectionState: () => gridSelection,
    // Deliberately do not emit selectionChanged: the store must be cleared
    // synchronously even when AG Grid's selection event has not arrived yet.
    deselectAll: vi.fn(() => {
      gridSelection = emptySelection();
    }),
    getGridOption: () => ({
      totalRowCount: 2,
      filteredRowCount: 2,
      shownKey: gridShownKey,
    }),
    getRowNode: (id) => ({ data: { row_id: id } }),
    onFilterChanged: vi.fn(() => {
      const query = useDevelopSearchStore.getState().search;
      h.gridRead(query);
      return new Promise((resolve) => {
        finishGridRead = () => {
          visibleSearch = query;
          gridAnswered();
          resolve();
        };
      });
    }),
  };
  h.get.mockImplementation(async (url, options) => {
    if (url !== endpoints.develop.getDatasetDetail(DATASET)) {
      throw new Error(`Unexpected read: ${url}`);
    }
    const query = JSON.parse(options.params.search).key;
    return {
      data: { result: { table: ROWS[query], metadata: { has_more: false } } },
    };
  });
  // DeleteRowView's answer (develop_dataset.py): it deletes the confirmed
  // number or refuses.
  h.remove.mockImplementation(async (_url, { data }) => ({
    data: {
      status: true,
      result: "Row deleted successfully",
      deleted_rows: data.confirmed_count,
    },
  }));
  h.post.mockResolvedValue({ data: { result: { rows: 2, cells: 4 } } });
  const noNetwork = () => {
    throw new Error("Network is forbidden in this test");
  };
  vi.stubGlobal("fetch", vi.fn(noNetwork));
  xhrOpen = vi
    .spyOn(XMLHttpRequest.prototype, "open")
    .mockImplementation(noNetwork);
});

afterEach(() => {
  cleanup();
  client.clear();
  vi.clearAllTimers();
  vi.useRealTimers();
  // Restore only this file's spy: restoring every mock also resets the
  // shared window.matchMedia mock the page's media queries read.
  xhrOpen?.mockRestore();
  vi.unstubAllGlobals();
  setLaunchOverrideForTest(null);
  setRealBackendForTests(null);
  useDevelopSelectedRowsStore.setState(emptySelection());
  useDevelopSearchStore.setState({ search: "" });
});

describe("W5-A-002 launch classic search selection scope", () => {
  it.each([
    ["select-all", []],
    ["select-all with an alpha exclusion", ["alpha-1"]],
  ])(
    "clears %s before publishing beta or starting the debounce",
    (_label, excluded) => {
      mountToolbar();
      selectAll(excluded);
      const atSearchChange = [];
      const unsubscribe = useDevelopSearchStore.subscribe(({ search }) => {
        atSearchChange.push({
          search,
          store: selection(),
          grid: gridSelection,
        });
      });
      try {
        fireEvent.change(screen.getByRole("textbox", { name: "Search rows" }), {
          target: { value: "beta" },
        });
      } finally {
        unsubscribe();
      }
      expect(atSearchChange).toEqual([
        { search: "beta", store: emptySelection(), grid: emptySelection() },
      ]);
      expect(h.gridApi.current.deselectAll).toHaveBeenCalledTimes(1);
      expect(selection()).toEqual(emptySelection());
      expect(visibleSearch).toBe("alpha");
      expect(h.gridApi.current.onFilterChanged).not.toHaveBeenCalled();
      expect(h.get).not.toHaveBeenCalled();
      expectNoWrites();
    },
  );

  const actions = ["Delete", "Duplicate", "Run"].flatMap((name) => [
    [name, "select-all", []],
    [name, "select-all with an alpha exclusion", ["alpha-1"]],
  ]);
  it.each(actions)(
    "%s needs fresh beta selection after %s, including an open confirmation",
    async (name, _label, excluded) => {
      expect(datasetCaps()).toMatchObject({
        real: true,
        gridWrites: "classic",
        selectionStatusTags: false,
        selectionDownload: true,
      });
      expect(ROWS.alpha).toHaveLength(ROWS.beta.length);
      mountToolbar();
      selectAll(excluded);
      const previousConfirm = openAction(name);
      fireEvent.change(screen.getByRole("textbox", { name: "Search rows" }), {
        target: { value: "beta" },
      });
      // Try to use the old confirmation before the 300 ms debounce. The
      // real selected-row store must unmount it, not leave an actionable bar.
      fireEvent.click(previousConfirm);
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      expectNoWrites();
      expect(h.get).not.toHaveBeenCalled();
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
      ["Delete", "Duplicate", "Run"].forEach((action) => {
        expect(
          screen.queryByRole("button", { name: action, exact: true }),
        ).not.toBeInTheDocument();
      });
      expect(selection()).toEqual(emptySelection());
      expect(h.gridApi.current.getServerSideSelectionState()).toEqual(
        emptySelection(),
      );
      expect(visibleSearch).toBe("alpha");

      await act(async () => {
        await vi.advanceTimersByTimeAsync(300);
      });
      expect(h.gridRead).toHaveBeenCalledWith("beta");
      expect(visibleSearch).toBe("alpha");
      expect(selection()).toEqual(emptySelection());
      expectNoWrites();
      await act(async () => {
        finishGridRead();
      });
      expect(visibleSearch).toBe("beta");
      expect(
        screen.queryByRole("button", { name, exact: true }),
      ).not.toBeInTheDocument();

      selectAll();
      fireEvent.click(openAction(name));
      await act(async () => {
        await vi.advanceTimersByTimeAsync(0);
      });
      if (name === "Delete") {
        // The server finds the rows of this search itself.
        expect(h.get).not.toHaveBeenCalled();
        expect(h.remove).toHaveBeenCalledExactlyOnceWith(
          endpoints.develop.deleteDatasetRow(DATASET),
          {
            data: {
              row_ids: [],
              selected_all_rows: false,
              selection: {
                filters: [],
                search: searched("beta"),
                exclude_row_ids: [],
              },
              confirmed_count: 2,
            },
          },
        );
        expect(h.post).not.toHaveBeenCalled();
        return;
      }
      expect(h.get).toHaveBeenCalledTimes(1);
      expect(JSON.parse(h.get.mock.calls[0][1].params.search).key).toBe("beta");
      const rowIds = ROWS.beta.map((row) => row.row_id);
      if (name === "Duplicate") {
        expect(h.post).toHaveBeenCalledExactlyOnceWith(
          endpoints.develop.duplicateDatasetRows(DATASET),
          { row_ids: rowIds, num_copies: 1, selected_all_rows: false },
        );
        expect(h.remove).not.toHaveBeenCalled();
      } else {
        expect(h.post).toHaveBeenCalledTimes(2);
        expect(h.post).toHaveBeenCalledWith(endpoints.develop.evaluateRows(), {
          user_eval_metric_ids: ["eval-column"],
          row_ids: rowIds,
          selected_all_rows: false,
        });
        expect(h.post).toHaveBeenCalledWith(
          endpoints.develop.evaluateRunRows(),
          {
            run_prompt_ids: ["prompt-column"],
            row_ids: rowIds,
            selected_all_rows: false,
          },
        );
        expect(h.remove).not.toHaveBeenCalled();
      }
    },
  );

  it("clearing Search rows also invalidates the selection", () => {
    mountToolbar();
    selectAll(["alpha-1"]);
    fireEvent.click(screen.getByRole("button", { name: "Clear search" }));
    expect(useDevelopSearchStore.getState().search).toBe("");
    expect(selection()).toEqual(emptySelection());
    expect(gridSelection).toEqual(emptySelection());
    expect(h.gridApi.current.onFilterChanged).not.toHaveBeenCalled();
    expectNoWrites();
  });

  it("clears explicit row ids even if the grid API is unavailable", () => {
    h.gridApi.current = null;
    const { result } = renderHook(() => useDataToolbarView(DATASET), {
      wrapper: MemoryRouter,
    });
    act(() => {
      useDevelopSelectedRowsStore.setState({
        selectAll: false,
        toggledNodes: ["alpha-1"],
      });
      result.current.setSearchExtended("beta");
    });
    expect(selection()).toEqual(emptySelection());
  });

  it("keeps selection when the search value has not changed", () => {
    const { result } = renderHook(() => useDataToolbarView(DATASET), {
      wrapper: MemoryRouter,
    });
    selectAll(["alpha-1"]);
    act(() => {
      result.current.setSearchExtended("alpha");
    });
    expect(selection()).toEqual({ selectAll: true, toggledNodes: ["alpha-1"] });
    expect(h.gridApi.current.deselectAll).not.toHaveBeenCalled();
  });
});

// dataset_version_save.py takes at most 10,000 row ids an operation and
// snapshots at most 100,000 rows and 128 MiB of text. The page cannot know
// the text size, so no delete is staged on the real backend.
describe("a delete with dataset versions claimed", () => {
  const datasetRows = (total_rows) =>
    client.setQueryData(["dataset-detail", DATASET, 0, [], [], ""], {
      data: { result: { table: ROWS.alpha, metadata: { total_rows } } },
    });
  const clickDelete = () =>
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));

  beforeEach(() => {
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
    });
    useChangeSetStore.setState({ sets: {} });
  });
  afterEach(() => useChangeSetStore.setState({ sets: {} }));

  it.each([
    ["two rows of a small dataset", 20_000, 2],
    ["any row above 100,000 rows", 100_001, 2],
    ["more than 10,000 rows", 20_000, 10_001],
  ])("asks first, then deletes %s at once", async (_name, total, selected) => {
    datasetRows(total);
    h.gridApi.current.getGridOption = () => ({
      totalRowCount: selected,
      filteredRowCount: selected,
      shownKey: gridShownKey,
    });
    mountToolbar();
    selectAll();
    clickDelete();
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent("This can't be undone.");
    expect(h.remove).not.toHaveBeenCalled();
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    expect(h.remove).toHaveBeenCalledExactlyOnceWith(
      endpoints.develop.deleteDatasetRow(DATASET),
      {
        data: {
          row_ids: [],
          selected_all_rows: false,
          selection: {
            filters: [],
            search: searched("alpha"),
            exclude_row_ids: [],
          },
          confirmed_count: selected,
        },
      },
    );
    expect(useChangeSetStore.getState().getOps(DATASET)).toEqual([]);
    // Nothing waits for a version, so no Undo or restore is offered.
    expect(h.snack).toHaveBeenCalledExactlyOnceWith(
      `${selected} rows deleted`,
      { variant: "success" },
    );
    expect(h.notify).not.toHaveBeenCalled();
  });

  it("asks for the unsaved changes to be saved or discarded first", () => {
    datasetRows(20_000);
    useChangeSetStore.getState().addOp(DATASET, {
      op: "update_cell",
      row_id: "alpha-1",
      column_id: "c1",
      value: "edited",
    });
    mountToolbar();
    selectAll();
    clickDelete();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expect(h.snack).toHaveBeenCalledWith(
      expect.stringMatching(
        /^Save or discard your unsaved changes first.*can't be undone\.$/,
      ),
      { variant: "info" },
    );
    expectNoWrites();
    // The edit still waits, and no delete joined it.
    expect(useChangeSetStore.getState().getOps(DATASET)).toEqual([
      expect.objectContaining({ op: "update_cell", value: "edited" }),
    ]);
  });
});

// DeleteRowView reads no filter with `selected_all_rows: true`: it deletes
// every row of the dataset but `row_ids`. A narrowed grid must never send it.
// select-all-views.test.jsx covers every view with every action.
describe("the delete of a select-all", () => {
  const settle = () =>
    act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
  const setView = (patch) =>
    useDataGridViewStore.setState({
      views: {
        [DATASET]: {
          ...useDataGridViewStore.getState().view(DATASET),
          ...patch,
        },
      },
    });
  const filterColumn = () =>
    useDevelopFilterStore.setState({
      filters: [
        {
          id: "f1",
          columnId: "c1",
          filterConfig: {
            filterType: "text",
            filterOp: "equals",
            filterValue: "alpha",
          },
        },
      ],
    });
  const tableReads = () =>
    h.get.mock.calls.filter(
      ([url]) => url === endpoints.develop.getDatasetDetail(DATASET),
    );
  const expectDeleted = (data) =>
    expect(h.remove).toHaveBeenCalledExactlyOnceWith(
      endpoints.develop.deleteDatasetRow(DATASET),
      { data },
    );

  beforeEach(() => {
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
    });
    useChangeSetStore.setState({ sets: {} });
    useDevelopSearchStore.setState({ search: "" });
    // GetDatasetTableView's answer: the rows the filters leave.
    h.get.mockResolvedValue({
      data: {
        status: true,
        result: {
          metadata: {
            dataset_name: "Query scope",
            total_rows: 2,
            total_pages: 1,
            page_size: 500,
            current_page_index: 0,
            has_more: false,
            next_page_index: null,
            next_cursor: null,
            is_exact: false,
            snapshot_bound: false,
            error_messages: [],
          },
          column_config: [],
          table: ROWS.alpha.map((row, order) => ({ ...row, order })),
        },
      },
    });
  });

  it.each([
    ["every row", []],
    ["every row but the unticked one", ["alpha-1"]],
  ])(
    "deletes %s of an unfiltered dataset in one short request",
    async (_label, unticked) => {
      mountToolbar();
      selectAll(unticked);
      fireEvent.click(openAction("Delete"));
      await settle();
      // No row is read or named first: a big dataset's ids pass the server's
      // body limit.
      expect(tableReads()).toHaveLength(0);
      const count = 2 - unticked.length;
      expectDeleted({
        row_ids: unticked,
        selected_all_rows: true,
        confirmed_count: count,
      });
      expect(h.snack).toHaveBeenCalledExactlyOnceWith(
        `${count} row${count === 1 ? "" : "s"} deleted`,
        { variant: "success" },
      );
    },
  );

  const system = (column_id, filter_type, filter_op, filter_value) => ({
    column_id,
    filter_config: expect.objectContaining({
      filter_type,
      filter_op,
      filter_value,
    }),
  });
  it.each([
    [
      "a column filter",
      filterColumn,
      { filters: [system("c1", "text", "equals", "alpha")] },
    ],
    [
      "a search",
      () => useDevelopSearchStore.setState({ search: "alpha" }),
      { filters: [], search: searched("alpha") },
    ],
    [
      "a split",
      () => setView({ splitIds: ["split-1"] }),
      { filters: [system("system:splits", "categorical", "in", ["split-1"])] },
    ],
    [
      "Failed only",
      () => setView({ failedOnly: true }),
      { filters: [system("system:row_failed", "boolean", "equals", true)] },
    ],
    [
      "a set of linked rows",
      () => setView({ rowIds: ["alpha-1", "alpha-2"] }),
      {
        filters: [
          system("system:row_ids", "categorical", "in", ["alpha-1", "alpha-2"]),
        ],
      },
    ],
  ])("sends the filters when %s narrows the grid", async (...args) => {
    const [, narrow, narrowing] = args;
    narrow();
    mountToolbar();
    selectAll(["alpha-1"]);
    fireEvent.click(openAction("Delete"));
    await settle();
    // The server finds these rows as the table read does. A server that does
    // not know `selection` sees no row and no "every row", and refuses.
    expect(tableReads()).toHaveLength(0);
    expectDeleted({
      row_ids: [],
      selected_all_rows: false,
      selection: { ...narrowing, exclude_row_ids: ["alpha-1"] },
      confirmed_count: 1,
    });
  });

  it("waits while a linked view's splits are not filters yet", async () => {
    setView({ pendingSplitNames: "hard" });
    mountToolbar();
    selectAll();
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    await settle();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
    expectNoWrites();
    expect(h.snack).toHaveBeenCalledExactlyOnceWith(
      "The rows are still loading. Try again in a moment.",
      { variant: "error" },
    );
  });

  it("deletes nothing when a filter comes on after the confirm opened", async () => {
    mountToolbar();
    selectAll();
    const confirm = openAction("Delete");
    act(filterColumn);
    fireEvent.click(confirm);
    await settle();
    expectNoWrites();
    expect(h.snack).toHaveBeenCalledExactlyOnceWith(
      "The rows changed since you selected them. Check them and select again.",
      { variant: "error" },
    );
    expect(selection()).toEqual(emptySelection());
  });

  it("says why the server refused, and lets go of the selection", async () => {
    const sentence =
      "You confirmed 2 rows, but this would delete 900 rows. Nothing was deleted. Check the rows and try again.";
    h.remove.mockRejectedValue({
      status: false,
      code: "row_count_changed",
      result: sentence,
      message: sentence,
      statusCode: 409,
    });
    mountToolbar();
    selectAll();
    fireEvent.click(openAction("Delete"));
    await settle();
    expect(h.snack).toHaveBeenCalledExactlyOnceWith(sentence, {
      variant: "error",
    });
    expect(selection()).toEqual(emptySelection());
    expect(h.refresh).toHaveBeenCalled();
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument();
  });
});

describe("launch with dataset versions claimed", () => {
  it("duplicates the selection at once, as the backend writes it", async () => {
    setLaunchOverrideForTest({
      launch: true,
      experimentsBasic: true,
      madeReal: madeRealSurfaceIds(),
    });
    expect(datasetCaps()).toMatchObject({
      real: true,
      gridWrites: "versioned",
    });
    // duplicate-rows has no pending mode: it saves the copies and answers
    // their ids, never change-set operations.
    h.post.mockResolvedValueOnce({
      data: {
        result: {
          source_rows: 2,
          copies_per_row: 1,
          total_new_rows: 2,
          new_row_ids: ["copy-1", "copy-2"],
        },
      },
    });
    mountToolbar();
    selectAll();
    fireEvent.click(openAction("Duplicate"));
    await act(async () => {
      await vi.advanceTimersByTimeAsync(0);
    });
    const rowIds = ROWS.alpha.map((row) => row.row_id);
    expect(h.post).toHaveBeenCalledExactlyOnceWith(
      endpoints.develop.duplicateDatasetRows(DATASET),
      { row_ids: rowIds, num_copies: 1, selected_all_rows: false },
    );
    expect(h.snack).toHaveBeenCalledWith("Added 2 rows (copies of 2 rows)", {
      variant: "success",
    });
    expect(h.refresh).toHaveBeenCalled();
    // Saved now: nothing joins the pending change set and no Undo is offered.
    expect(useChangeSetStore.getState().getOps(DATASET)).toEqual([]);
    expect(h.notify).not.toHaveBeenCalled();
    // The click is tracked too; the success event fires exactly once.
    expect(
      h.track.mock.calls.filter(
        ([event]) => event === "duplicateRowSuccessful",
      ),
    ).toHaveLength(1);
  });
});
