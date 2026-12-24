// Select all, in every view the dataset grid can show, with every action the
// selection bar has: each action covers exactly the rows the grid shows, and
// none runs while the rows can't be known. The grid's own data source and the
// bar talk to one small server that answers and deletes as the backend does
// (GetDatasetTableView, build_version_table, dataset_row_delete.py).
import React, { useEffect } from "react";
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
import { setLaunchOverrideForTest } from "src/launch/launchSwitch";
import { madeRealSurfaceIds } from "src/launch/madeReal";
import { setRealBackendForTests } from "src/sections/develop/realBackendCaps";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  remove: vi.fn(),
  refresh: vi.fn(),
  snack: vi.fn(),
  gridApi: { current: null },
  noop: () => {},
  Null: () => null,
  queue: null,
  exported: null,
  evidence: null,
  splits: null,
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
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner", user: {} }),
}));
vi.mock("src/utils/Mixpanel", () => {
  const names = new Proxy({}, { get: (_target, key) => key });
  return { trackEvent: h.noop, Events: names, PropertyName: names };
});
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: (...args) => h.snack(...args),
}));
vi.mock("src/components/iconify/iconify", () => ({ default: h.Null }));
vi.mock("src/components/svg-color/svg-color", () => ({ default: h.Null }));
vi.mock("../../Duplicate/DuplicateRowAction", () => ({ default: h.Null }));
vi.mock("../../Versions/PendingChangesGate", () => ({
  usePendingChangesGate: () => (_kind, proceed) => proceed(),
}));
vi.mock("src/sections/common/AddData/SyntheticMoreAction", () => ({
  default: h.Null,
}));

/* eslint-disable react/prop-types */
vi.mock("src/sections/common/export/ExportDialog", () => ({
  DatasetExportDialog: ({ currentFilter }) => {
    if (currentFilter) h.exported = currentFilter;
    return null;
  },
}));
vi.mock(
  "src/sections/annotations/queues/components/add-to-queue-dialog",
  () => ({
    default: ({ sourceIds }) => {
      h.queue = sourceIds;
      return null;
    },
  }),
);
vi.mock(
  "src/sections/simulate/environments/evidence/CreateEnvironmentTestDialog",
  () => ({
    default: ({ ids, selectedAllRows }) => {
      h.evidence = { ids, selectedAllRows };
      return null;
    },
  }),
);
vi.mock("../../Splits/AssignSplitsMenu", () => ({
  default: ({ anchorEl, loading, rowIds }) => {
    if (anchorEl && !loading) h.splits = rowIds;
    return null;
  },
}));
vi.mock("../../DataMenuList/DataMenuList", () => ({
  default: ({ onMergeRows, onCreateDatasetRows }) => (
    <>
      <button type="button" onClick={() => onMergeRows("target")}>
        Merge
      </button>
      <button type="button" onClick={() => onCreateDatasetRows("Copy")}>
        Create
      </button>
    </>
  ),
}));
vi.mock("../../../Common/CustomDialog/CustomDialog", () => ({
  default: ({ open, title, actionButton, onClickAction, children }) =>
    open ? (
      <div role="dialog" aria-label={title}>
        {children}
        <button type="button" onClick={onClickAction}>
          {actionButton}
        </button>
      </div>
    ) : null,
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

import DevelopDataSelectionActive from "../../../DevelopBarRightSection/DevelopDataSelectionActive";
import { getDataSource } from "../../DevelopDataV2";
import {
  useDevelopFilterStore,
  useDevelopSearchStore,
  useDevelopSelectedRowsStore,
  useRunExperimentStore,
} from "../../../states";
import { useChangeSetStore } from "../../Versions/changeSetStore";
import { useAsOfViewStore } from "../../Versions/versionedSource";
import { resolveSelectedRows } from "../selectionRows";
import { useDataGridViewStore } from "../useDataGridView";

const DATASET = "all-views-dataset";
const TEXT = {
  r1: "alpha",
  r2: "alpha",
  r3: "beta",
  r4: "alpha",
  r5: "beta",
  r6: "alpha",
  r7: "beta",
  r8: "beta",
};
const ALL = Object.keys(TEXT);
// v6 is the last saved version. It has r6 and r7, which v5 does not; r8 is
// live but in no version yet. v6 changed r1.
const VERSIONS = [
  { id: "version-6", number: 6, is_latest: true },
  { id: "version-5", number: 5, is_latest: false },
];
const TABLES = {
  "version-5 since undefined": ["r1", "r2", "r3", "r4", "r5"],
  "version-5 since added": ["r6", "r7"],
  "version-6 since modified": [],
  "version-6 in modified": ["r1"],
};

// The table leaves out a row with no number when it is sorted by "score".
const SCORED = ["r1", "r2", "r5", "r7"];

let live;
let client;
// AG Grid's sorted columns.
let sorted;

const passes = (id, { column_id, filter_config: { filter_value } }) => {
  if (column_id === "c1") return TEXT[id] === filter_value;
  if (column_id === "system:splits") return ["r1", "r5"].includes(id);
  if (column_id === "system:row_failed") return id === "r2";
  if (column_id === "system:row_ids") return filter_value.includes(id);
  throw new Error(`Unknown filter ${column_id}`);
};
const narrow = (ids, { filters = [], search, sort = [] }) =>
  ids.filter(
    (id) =>
      filters.every((f) => passes(id, f)) &&
      (!search?.key || TEXT[id].includes(search.key)) &&
      sort.every(({ column_id }) => {
        expect(column_id).toBe("score");
        return SCORED.includes(id);
      }),
  );

const page = (ids, params) => ({
  data: {
    status: true,
    result: {
      table: ids.map((row_id, order) => ({ row_id, order })),
      column_config: [],
      metadata: {
        total_rows: ids.length,
        total_pages: 1,
        page_size: params.page_size,
        current_page_index: params.current_page_index,
        has_more: false,
        next_page_index: null,
        error_messages: [],
      },
    },
  },
});

const serveGet = async (url, { params = {} } = {}) => {
  if (url === endpoints.develop.versions.list(DATASET))
    return {
      data: {
        status: true,
        result: {
          dataset_id: DATASET,
          versions: VERSIONS,
          ...params,
          has_more: false,
        },
      },
    };
  const narrowing = {
    filters: JSON.parse(params.filters ?? "[]"),
    search: params.search ? JSON.parse(params.search) : null,
    sort: JSON.parse(params.sort ?? "[]"),
  };
  if (url === endpoints.develop.getDatasetDetail(DATASET))
    return page(narrow([...live], narrowing), params);
  const version = VERSIONS.find(
    ({ id }) => url === endpoints.develop.versions.table(DATASET, id),
  );
  const table =
    version &&
    TABLES[`${version.id} ${params.compare ?? "since"} ${params.change}`];
  if (!table) throw new Error(`Unexpected read: ${url}`);
  return page(narrow(table, narrowing), params);
};

const refuse = (statusCode, sentence) => {
  // The shape axios.js rejects with.
  throw { status: false, statusCode, result: sentence, message: sentence };
};
/** DeleteRowView with dataset_row_delete.py, on `live`. */
const serveDelete = async (url, { data }) => {
  expect(url).toBe(endpoints.develop.deleteDatasetRow(DATASET));
  const { row_ids, selected_all_rows, selection, confirmed_count } = data;
  let gone;
  if (selection) {
    if (row_ids.length || selected_all_rows || confirmed_count == null)
      refuse(400, "Send selection alone.");
    if (
      !selection.filters.length &&
      !selection.search?.key &&
      !selection.sort?.length
    )
      refuse(400, "Nothing narrows this selection.");
    gone = narrow([...live], selection).filter(
      (id) => !selection.exclude_row_ids.includes(id),
    );
  } else if (selected_all_rows)
    gone = [...live].filter((id) => !row_ids.includes(id));
  else gone = row_ids;
  if (!gone.length) refuse(400, "Row IDs are required for this operation.");
  if (confirmed_count != null && gone.length !== confirmed_count)
    refuse(409, "Another number of rows was confirmed.");
  gone.forEach((id) => live.delete(id));
  return {
    data: {
      status: true,
      result: "Row deleted successfully",
      deleted_rows: gone.length,
    },
  };
};

const filterAlpha = () =>
  useDevelopFilterStore.getState().setFilters([
    {
      id: "f1",
      columnId: "c1",
      filterConfig: {
        filterType: "text",
        filterOp: "equals",
        filterValue: "alpha",
      },
    },
  ]);
const search = (text) => useDevelopSearchStore.setState({ search: text });
const setGridView = (patch) =>
  useDataGridViewStore.setState((s) => ({
    views: { [DATASET]: { ...s.view(DATASET), ...patch } },
  }));
const setVersionView = (patch) =>
  useAsOfViewStore.getState().setView(DATASET, patch);
const openVersion = (number) =>
  window.history.replaceState(null, "", `/?version=${number}`);
const sortByScore = () => {
  sorted = [{ colId: "score", sort: "desc", sortIndex: 0 }];
};

const VIEWS = [
  ["every row", () => {}, ALL],
  ["a column filter", filterAlpha, ["r1", "r2", "r4", "r6"]],
  ["a search", () => search("bet"), ["r3", "r5", "r7", "r8"]],
  [
    "a filter and a search",
    () => (filterAlpha(), search("alp")),
    ["r1", "r2", "r4", "r6"],
  ],
  ["a split", () => setGridView({ splitIds: ["s1"] }), ["r1", "r5"]],
  ["Failed only", () => setGridView({ failedOnly: true }), ["r2"]],
  ["linked rows", () => setGridView({ rowIds: ["r3", "r8"] }), ["r3", "r8"]],
  [
    "the rows added after v5",
    () => setVersionView({ addedSince: 5 }),
    ["r6", "r7"],
  ],
  [
    "the rows added after v5, filtered",
    () => (setVersionView({ addedSince: 5 }), filterAlpha()),
    ["r6"],
  ],
  [
    "the rows added after v5, searched",
    () => (setVersionView({ addedSince: 5 }), search("beta")),
    ["r7"],
  ],
  ["a sort that leaves rows out", sortByScore, SCORED],
  [
    "a sort and a filter",
    () => {
      sortByScore();
      filterAlpha();
    },
    ["r1", "r2"],
  ],
  [
    "the rows added after v5, sorted",
    () => {
      sortByScore();
      setVersionView({ addedSince: 5 });
    },
    ["r7"],
  ],
  // A link to the latest version by its number, before the URL drops it.
  ["the latest version by number", () => openVersion(6), ALL],
  [
    "the rows the latest version changed",
    () => {
      openVersion(6);
      setVersionView({ compare: "in", change: "modified" });
    },
    ["r1"],
  ],
];

const theme = createTheme({ palette: palette("light") });
const button = (name) => screen.getByRole("button", { name, exact: true });

/** The grid reads its first page; `context` stays as its data source set it. */
async function readGrid() {
  const source = getDataSource(
    client,
    DATASET,
    h.noop,
    h.noop,
    h.noop,
    { current: null },
    true,
  );
  const shown = await new Promise((resolve, reject) => {
    source.getRows({
      api: h.gridApi.current,
      request: { startRow: 0, sortModel: sorted },
      success: ({ rowData }) => resolve(rowData.map((r) => r.row_id)),
      fail: () => reject(new Error("The grid read failed")),
    });
  });
  source.destroy();
  return shown;
}

const mountBar = (search = "") =>
  render(
    <QueryClientProvider client={client}>
      <ThemeProvider theme={theme}>
        <MemoryRouter initialEntries={[`/develop/${DATASET}${search}`]}>
          <Routes>
            <Route
              path="/develop/:dataset"
              element={<DevelopDataSelectionActive />}
            />
          </Routes>
        </MemoryRouter>
      </ThemeProvider>
    </QueryClientProvider>,
  );
const selectAll = (toggledNodes = []) =>
  useDevelopSelectedRowsStore.setState({ selectAll: true, toggledNodes });
const confirm = (name) => {
  fireEvent.click(button(name));
  fireEvent.click(
    within(screen.getByRole("dialog")).getByRole("button", { name }),
  );
};
const posted = (url) =>
  h.post.mock.calls.filter(([to]) => to === url).map(([, body]) => body);
const ops = () => useChangeSetStore.getState().getOps(DATASET);

/** The rows each action went for, once it has gone. */
const ROW_ACTIONS = {
  Duplicate: async () => {
    confirm("Duplicate");
    await waitFor(() => expect(h.post).toHaveBeenCalled());
    const [body] = posted(endpoints.develop.duplicateDatasetRows(DATASET));
    expect(body.selected_all_rows).toBe(false);
    return body.row_ids;
  },
  Run: async () => {
    confirm("Run");
    await waitFor(() => {
      expect(posted(endpoints.develop.evaluateRows())).toHaveLength(1);
      expect(posted(endpoints.develop.evaluateRunRows())).toHaveLength(1);
    });
    const [evals] = posted(endpoints.develop.evaluateRows());
    const [prompts] = posted(endpoints.develop.evaluateRunRows());
    expect(evals.selected_all_rows).toBe(false);
    expect(prompts).toMatchObject({
      row_ids: evals.row_ids,
      selected_all_rows: false,
    });
    return evals.row_ids;
  },
  "Add to dataset": async () => {
    fireEvent.click(button("Merge"));
    await waitFor(() => expect(h.post).toHaveBeenCalled());
    const [body] = posted(endpoints.develop.mergeDatasetRows(DATASET));
    expect(body.selected_all_rows).toBe(false);
    return body.row_ids;
  },
  "Add to a new dataset": async () => {
    fireEvent.click(button("Create"));
    await waitFor(() => expect(h.post).toHaveBeenCalled());
    const [body] = posted(endpoints.develop.createDatasetRows(DATASET));
    expect(body.selected_all_rows).toBe(false);
    return body.row_ids;
  },
  "Add to queue": async () => {
    fireEvent.click(button("Add to queue"));
    await waitFor(() => expect(h.queue).toBeTruthy());
    return h.queue;
  },
  "New experiment": async () => {
    fireEvent.click(button("New experiment"));
    await waitFor(() =>
      expect(useRunExperimentStore.getState().prefill).toBeTruthy(),
    );
    return useRunExperimentStore.getState().prefill.row_ids;
  },
  Download: async () => {
    fireEvent.click(screen.getByTestId("selection-download"));
    await waitFor(() => expect(h.exported).toBeTruthy());
    return h.exported.filters[0].filter_config.filter_value;
  },
  "Create environment test": async () => {
    fireEvent.click(button("Create environment test"));
    await waitFor(() => expect(h.evidence).toBeTruthy());
    // The import knows no filter: "all but these" means of the whole dataset.
    return h.evidence.selectedAllRows
      ? ALL.filter((id) => !h.evidence.ids.includes(id))
      : h.evidence.ids;
  },
  // The footer's and the palette's Assign (CollabFooterLinks).
  Assign: async () => {
    const { selectAll: all, toggledNodes } =
      useDevelopSelectedRowsStore.getState();
    const rows = await resolveSelectedRows({
      datasetId: DATASET,
      api: h.gridApi.current,
      selectAll: all,
      toggledNodes,
    });
    return rows.map((r) => r.row_id);
  },
};
/** Offered only where changes wait for Save version. */
const STAGED_ACTIONS = {
  "Assign split": async () => {
    fireEvent.click(button("Assign split"));
    await waitFor(() => expect(h.splits).toBeTruthy());
    return h.splits;
  },
  Status: async () => {
    fireEvent.click(screen.getByTestId("selection-status"));
    fireEvent.click(screen.getByRole("menuitem", { name: "Approve" }));
    await waitFor(() => expect(ops()).toHaveLength(1));
    expect(ops()[0].op).toBe("set_status");
    return ops()[0].row_ids;
  },
  Delete: async () => {
    fireEvent.click(button("Delete"));
    await waitFor(() => expect(ops()).toHaveLength(1));
    expect(ops()[0].op).toBe("delete_rows");
    return ops()[0].row_ids;
  },
};

const launch = (real) => {
  setRealBackendForTests(real);
  setLaunchOverrideForTest(
    real
      ? {
          launch: true,
          experimentsBasic: true,
          madeReal: madeRealSurfaceIds(),
        }
      : null,
  );
};

beforeEach(() => {
  vi.clearAllMocks();
  launch(true);
  live = new Set(ALL);
  h.queue = h.exported = h.evidence = h.splits = null;
  h.get.mockImplementation(serveGet);
  h.remove.mockImplementation(serveDelete);
  h.post.mockResolvedValue({ data: { result: { rows: 1, cells: 1 } } });
  let context;
  sorted = [];
  h.gridApi.current = {
    getColumnState: () => [{ colId: "c1", sort: null }, ...sorted],
    setGridOption: (_name, value) => {
      context = value;
    },
    getGridOption: () => context,
    getRowNode: (id) => ({ data: { row_id: id } }),
    deselectAll: vi.fn(),
  };
  client = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
});

afterEach(() => {
  cleanup();
  client.clear();
  window.history.replaceState(null, "", "/");
  setLaunchOverrideForTest(null);
  setRealBackendForTests(null);
  useAsOfViewStore.setState({ views: {} });
  useDataGridViewStore.setState({ views: {} });
  useDevelopFilterStore.getState().resetFilters();
  useDevelopSearchStore.setState({ search: "" });
  useDevelopSelectedRowsStore.setState({ selectAll: false, toggledNodes: [] });
  useChangeSetStore.setState({ sets: {} });
  useRunExperimentStore.getState().reset();
});

describe.each(VIEWS)("select all while the grid shows %s", (...args) => {
  const [, open, shown] = args;
  const openGrid = async () => {
    act(() => void open());
    expect(await readGrid()).toEqual(shown);
  };

  it("deletes exactly those rows, and names their number first", async () => {
    await openGrid();
    selectAll();
    mountBar();
    fireEvent.click(button("Delete"));
    const dialog = screen.getByRole("dialog");
    expect(dialog).toHaveTextContent(
      `delete the selected ${shown.length} row${shown.length === 1 ? "" : "s"}?`,
    );
    expect(live.size).toBe(ALL.length);
    fireEvent.click(within(dialog).getByRole("button", { name: "Delete" }));
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    expect(h.snack).toHaveBeenCalledExactlyOnceWith(
      `${shown.length} row${shown.length === 1 ? "" : "s"} deleted`,
      { variant: "success" },
    );
    expect([...live]).toEqual(ALL.filter((id) => !shown.includes(id)));
    const [[, { data }]] = h.remove.mock.calls;
    expect(data.confirmed_count).toBe(shown.length);
    // The short form reads no filter: only for the plain latest rows.
    expect(data.selected_all_rows).toBe(args[0] === "every row");
  });

  it("deletes those rows but the unticked one", async () => {
    await openGrid();
    const [unticked, ...rest] = shown;
    selectAll([unticked]);
    mountBar();
    if (!rest.length) {
      // Nothing is left to act on: never "every row but this one".
      expect(screen.queryByRole("button")).not.toBeInTheDocument();
      return;
    }
    confirm("Delete");
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    expect([...live]).toEqual(ALL.filter((id) => !rest.includes(id)));
  });

  it("never deletes a row that arrives while the confirm is open", async () => {
    await openGrid();
    selectAll();
    mountBar();
    fireEvent.click(button("Delete"));
    TEXT.r9 = "a new beta";
    live.add("r9");
    // Where the new row belongs to the view, the number no longer fits and
    // nothing goes; elsewhere the confirmed rows go.
    const belongs = shown === ALL || args[0] === "a search";
    try {
      fireEvent.click(
        within(screen.getByRole("dialog")).getByRole("button", {
          name: "Delete",
        }),
      );
      await waitFor(() => expect(h.snack).toHaveBeenCalled());
      expect([...live]).toEqual([
        ...ALL.filter((id) => belongs || !shown.includes(id)),
        "r9",
      ]);
    } finally {
      delete TEXT.r9;
    }
  });

  it.each(Object.keys(ROW_ACTIONS))(
    "%s takes exactly those rows",
    async (name) => {
      await openGrid();
      selectAll();
      mountBar();
      expect((await ROW_ACTIONS[name]()).sort()).toEqual(shown);
      expect(h.remove).not.toHaveBeenCalled();
      expect(live.size).toBe(ALL.length);
    },
  );

  it.each(Object.keys(STAGED_ACTIONS))(
    "%s, where changes wait for a version, takes exactly those rows",
    async (name) => {
      launch(false);
      await openGrid();
      selectAll();
      mountBar();
      expect([...(await STAGED_ACTIONS[name]())].sort()).toEqual(shown);
      expect(h.remove).not.toHaveBeenCalled();
    },
  );
});

const UNKNOWN = [
  [
    "the grid still shows the rows of an earlier view",
    async () => {
      await readGrid();
      act(() => setVersionView({ addedSince: 5 }));
    },
  ],
  [
    "the filter went off and the grid has not read again",
    async () => {
      act(filterAlpha);
      await readGrid();
      act(() => useDevelopFilterStore.getState().resetFilters());
    },
  ],
  [
    "the sort went on and the grid has not read again",
    async () => {
      await readGrid();
      sortByScore();
    },
  ],
  [
    "a linked view's splits are not known yet",
    async () => {
      act(() => setGridView({ pendingSplitNames: "hard" }));
      await readGrid();
    },
  ],
  [
    "the rows are placeholders of a running import",
    async () => {
      h.get.mockImplementation(async (url, options) => {
        const answer = await serveGet(url, options);
        answer.data.result.is_processing_data = true;
        return answer;
      });
      await readGrid();
    },
  ],
];

describe.each(UNKNOWN)("select all while %s", (_name, arrive) => {
  const nothingHappened = async () => {
    await waitFor(() => expect(h.snack).toHaveBeenCalled());
    expect(h.snack.mock.calls[0]).toEqual([
      "The rows are still loading. Try again in a moment.",
      { variant: "error" },
    ]);
    expect(h.remove).not.toHaveBeenCalled();
    expect(h.post).not.toHaveBeenCalled();
    expect(live.size).toBe(ALL.length);
    expect(h.queue ?? h.exported ?? h.evidence).toBeNull();
    expect(useRunExperimentStore.getState().prefill).toBeNull();
    expect(h.refresh).toHaveBeenCalled();
  };

  it.each(["Delete", "Duplicate", "Run"])("%s does nothing", async (name) => {
    await arrive();
    selectAll();
    mountBar();
    if (name === "Delete") fireEvent.click(button(name));
    else confirm(name);
    await nothingHappened();
  });

  it.each([
    ["Add to dataset", () => button("Merge")],
    ["Add to a new dataset", () => button("Create")],
    ["Add to queue", () => button("Add to queue")],
    ["New experiment", () => button("New experiment")],
    ["Download", () => screen.getByTestId("selection-download")],
    ["Create environment test", () => button("Create environment test")],
  ])("%s does nothing", async (_action, find) => {
    await arrive();
    selectAll();
    mountBar();
    fireEvent.click(find());
    await nothingHappened();
  });

  it("Assign does nothing", async () => {
    await arrive();
    selectAll();
    await expect(ROW_ACTIONS.Assign()).rejects.toThrow("still loading");
  });
});

it("offers nothing for select all before the grid has read a page", async () => {
  selectAll();
  mountBar();
  expect(screen.queryByRole("button")).not.toBeInTheDocument();
  await expect(ROW_ACTIONS.Assign()).rejects.toThrow("still loading");
});

it.each([
  ["as saved", () => {}, ["r1", "r2", "r3", "r4", "r5"]],
  ["filtered", filterAlpha, ["r1", "r2", "r4"]],
  ["searched", () => search("bet"), ["r3", "r5"]],
  ["sorted", sortByScore, ["r1", "r2", "r5"]],
])(
  "downloads exactly the rows of an older version, %s",
  async (_name, open, shown) => {
    openVersion(5);
    act(() => void open());
    expect(await readGrid()).toEqual(shown);
    selectAll();
    mountBar("?version=5");
    // Off until the rows are read.
    await waitFor(() =>
      expect(screen.getByTestId("selection-download")).toBeEnabled(),
    );
    fireEvent.click(button(`Download (${shown.length})`));
    await waitFor(() => expect(h.exported).toBeTruthy());
    expect(h.exported.filters[0].filter_config.filter_value).toEqual(shown);
    // The older version is read-only.
    expect(screen.queryByRole("button", { name: "Delete" })).toBeNull();
  },
);

it("leaves the rows-added-after view once its rows are deleted", async () => {
  // That view lists the last saved version, which still has the rows.
  setVersionView({ addedSince: 5 });
  await readGrid();
  selectAll();
  mountBar();
  confirm("Delete");
  await waitFor(() => expect(live.size).toBe(ALL.length - 2));
  await waitFor(() =>
    expect(useAsOfViewStore.getState().views[DATASET].addedSince).toBeNull(),
  );
});

it("a late answer for an earlier view leaves the new view's count alone", async () => {
  let answerFirst;
  h.get.mockImplementationOnce(
    (...args) =>
      new Promise((resolve) => {
        answerFirst = () => resolve(serveGet(...args));
      }),
  );
  const slow = readGrid();
  await waitFor(() => expect(answerFirst).toBeTruthy());
  setVersionView({ addedSince: 5 });
  await readGrid();
  const context = h.gridApi.current.getGridOption("context");
  expect(context.totalRowCount).toBe(2);
  answerFirst();
  await slow;
  expect(h.gridApi.current.getGridOption("context")).toBe(context);
});
