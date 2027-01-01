import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { act, fireEvent, render } from "@testing-library/react";
import { MemoryRouter, useSearchParams } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { AllCommunityModule, ModuleRegistry } from "ag-grid-community";
import { AllEnterpriseModule } from "ag-grid-enterprise";

// Renders the real grid (AG Grid server-side row model) against a scripted
// dataset-detail endpoint: `server.isDone(request, kind)` decides whether the
// upload has finished processing when each request is served, and
// `server.delayMs(request, kind)` how long its response takes.
const { getMock, useEvalsListMock, gridState, server, Null, Passthrough } =
  vi.hoisted(() => ({
    getMock: vi.fn(),
    useEvalsListMock: vi.fn(() => ({ data: undefined })),
    gridState: { api: null },
    server: { isDone: () => false, delayMs: () => 0, requests: [] },
    Null: () => null,
    Passthrough: ({ children }) => children,
  }));

vi.mock("src/utils/axios", () => ({
  default: {
    get: (...args) => getMock(...args),
    put: vi.fn(() => Promise.resolve({ data: {} })),
  },
  endpoints: {
    develop: {
      getDatasetDetail: (id) => `/datasets/${id}/detail/`,
      updateDataset: (id) => `/datasets/${id}/`,
    },
  },
}));
vi.mock("../../Context/DevelopDetailContext", () => ({
  useDevelopDetailContext: () => ({
    setGridApi: (api) => {
      gridState.api = api;
    },
    setRefetchTable: () => {},
  }),
}));
vi.mock("src/auth/hooks", () => ({
  useAuthContext: () => ({ role: "Owner" }),
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => undefined }));
vi.mock("../developDataGrid.css", () => ({}));
vi.mock("src/api/develop/develop-detail", async (importOriginal) => ({
  ...(await importOriginal()),
  useDevelopDatasetList: () => ({ data: [] }),
}));
vi.mock("src/sections/common/EvaluationDrawer/getEvalsList", () => ({
  useEvalsList: useEvalsListMock,
}));
vi.mock("src/utils/Mixpanel", () => ({
  Events: {},
  PropertyName: {},
  trackEvent: vi.fn(),
}));
vi.mock("../common", async (importOriginal) => {
  const common = await importOriginal();
  return {
    ...common,
    getColumnConfig: (params) => {
      const { eachCol } = params;
      if (eachCol.origin_type === "run_prompt")
        return common.getColumnConfig(params);
      return {
        field: eachCol.id,
        colId: eachCol.id,
        headerName: eachCol.name,
      };
    },
  };
});
vi.mock("../DataTabStatusBar", () => ({ default: Null }));
// The real filter box keeps an enabled observer on the page-0 query, so every
// invalidation of that query refetches it.
vi.mock("../DevelopFilters/DevelopFilterBox", async () => {
  const { useDatasetColumnConfig } = await import(
    "src/api/develop/develop-detail"
  );
  return {
    default: function DevelopFilterBox() {
      useDatasetColumnConfig("dataset-1", false, true);
      return null;
    },
  };
});
vi.mock("../TopBanner", () => ({ default: Null }));
vi.mock("../AddRowData", () => ({ default: Null }));
vi.mock("../EditColumnName", () => ({ default: Null }));
vi.mock("../EditColumnType", () => ({ default: Null }));
vi.mock("../DeleteColumn", () => ({ default: Null }));
vi.mock("../AddEvaluationFeeback/AddEvaluationFeeback", () => ({
  default: Null,
}));
vi.mock("../ImprovePrompt/ImprovePrompt", () => ({ default: Null }));
vi.mock("../DoubleClickEditCell/DoubleClickEditCell", () => ({
  default: Null,
}));
vi.mock("src/components/PdfPreviewDrawer", () => ({ default: Null }));
vi.mock(
  "src/sections/common/DevelopCellRenderer/EvaluateCellRenderer/CompositeEvalDialog",
  () => ({ default: Null }),
);
vi.mock(
  "src/components/custom-audio/context-provider/AudioPlaybackContext",
  () => ({ AudioPlaybackProvider: Passthrough }),
);
vi.mock("../../Common/SingleImageViewer/SingleImageViewerProvider", () => ({
  default: Passthrough,
}));
vi.mock("../../Common/MultiImageViewer", () => ({
  MultiImageViewerProvider: Passthrough,
}));
vi.mock(
  "src/sections/common/DevelopCellRenderer/CellRenderers/RunningSkeletonRenderer",
  () => ({ default: Null }),
);

import { getDatasetQueryKey } from "src/api/develop/develop-detail";
import logger from "src/utils/logger";
import {
  useDevelopFilterStore,
  useDevelopSearchStore,
  useDevelopSelectedRowsStore,
} from "../../states";
import { describeShownRows } from "../DataGrid/shownRows";
import { useDataGridViewStore } from "../DataGrid/useDataGridView";
import { useAsOfViewStore } from "../Versions/versionedSource";
import DevelopDataV2 from "../DevelopDataV2";
import { DUMMY_ROWS } from "../common";

ModuleRegistry.registerModules([AllCommunityModule, AllEnterpriseModule]);

const COLUMNS = [{ id: "col-a", name: "question", status: "Completed" }];
const PROMPT = {
  ...COLUMNS[0],
  origin_type: "run_prompt",
  source_id: "prompt-1",
  data_type: "text",
  is_visible: true,
  status: "Running",
};
const firstPage = getDatasetQueryKey("dataset-1", 0, [], [], "");
const ROW_IDS = ["row-1", "row-2", "row-3"];
const PLACEHOLDER_IDS = DUMMY_ROWS.map(({ rowId }) => String(rowId));

const detailResponse = (_url, { params }) => {
  const kind = params.column_config_only ? "columns" : "page";
  const request = server.requests.length;
  const done = server.isDone(request, kind);
  server.requests.push(`${kind}:${done ? "done" : "processing"}`);
  let result;
  if (!done) {
    result = { column_config: [], is_processing_data: true };
    if (kind === "page") {
      result = { ...result, table: [], metadata: { total_rows: 0 } };
    }
  } else if (kind === "columns") {
    result = { column_config: server.columns };
  } else {
    result = {
      column_config: server.columns,
      table: (params.current_page_index ? ["row-31"] : ROW_IDS).map(
        (row_id) => ({
          row_id,
          "col-a": { cell_value: "reply" },
        }),
      ),
      metadata: { total_rows: params.current_page_index ? 31 : ROW_IDS.length },
    };
  }
  return new Promise((resolve) => {
    setTimeout(
      () => resolve({ data: { result } }),
      server.delayMs(request, kind),
    );
  });
};

const gridRowIds = () => {
  const ids = [];
  gridState.api.forEachNode((node) =>
    ids.push(String(node.data?.row_id ?? node.data?.rowId)),
  );
  return ids;
};

// Step in small slices so React renders and runs effects between timers,
// as a browser would; one long act() would hold them back until the end.
const advance = async (ms) => {
  for (let elapsed = 0; elapsed < ms; elapsed += 250) {
    await act(async () => {
      await vi.advanceTimersByTimeAsync(250);
    });
  }
};

const createClient = () =>
  new QueryClient({
    defaultOptions: { queries: { retry: false, staleTime: 5000 } },
  });

// `versioned` is the dataset page's grid; scenario grids are not.
const renderGrid = (client = createClient(), { versioned, extra } = {}) =>
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <DevelopDataV2 datasetId="dataset-1" versioned={versioned} />
        {extra}
      </MemoryRouter>
    </QueryClientProvider>,
  );

describe("DevelopDataV2 while an uploaded file is processing", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    gridState.api = null;
    server.requests = [];
    server.columns = COLUMNS;
    server.isDone = () => false;
    server.delayMs = () => 0;
    getMock.mockReset();
    getMock.mockImplementation(detailResponse);
  });

  afterEach(() => {
    useDevelopSearchStore.getState().setSearch("");
    vi.useRealTimers();
  });

  it.each(["Completed", "Failed"])(
    "shows %s when search finishes the run before the first poll",
    async (status) => {
      server.isDone = () => true;
      server.columns = [PROMPT];
      const client = createClient();
      const view = renderGrid(client);
      await advance(1000);
      expect(
        view.getByRole("status", { name: "Run Prompt: Running" }),
      ).toBeInTheDocument();
      const table = client.getQueryData(firstPage).data.result.table;
      useDevelopSearchStore.getState().setSearch("reply");
      server.columns = [{ ...PROMPT, status }];
      await act(async () => {
        await vi.advanceTimersByTimeAsync(300);
      });
      const before = server.requests.length;
      act(() => gridState.api.onFilterChanged());
      await advance(1500);
      expect(server.requests.slice(before)).toContain("page:done");
      const settled = server.requests.length;
      await advance(15000);
      expect(server.requests).toHaveLength(settled);
      expect(
        view.getByRole("status", { name: /Run Prompt:/ }),
      ).toHaveAccessibleName("Run Prompt: " + status);
      expect(client.getQueryData(firstPage).data.result.table).toBe(table);
    },
  );

  const nextBlock = () => {
    const api = gridState.api;
    const success = vi.fn();
    const load = api.getGridOption("serverSideDatasource").getRows({
      api,
      request: { startRow: 30, sortModel: [] },
      success,
    });
    return { load, success };
  };

  it.each(["Completed", "Failed"])(
    "syncs %s from the next block without replacing first-page rows",
    async (status) => {
      server.isDone = () => true;
      server.columns = [PROMPT];
      const client = createClient();
      const view = renderGrid(client);
      await advance(1000);
      const table = client.getQueryData(firstPage).data.result.table;
      server.columns = [{ ...PROMPT, status }];
      await client.invalidateQueries({
        queryKey: firstPage,
        exact: true,
        refetchType: "none",
      });
      const { load, success } = nextBlock();
      await advance(1000);
      await load;
      expect(success.mock.calls[0][0].rowData[0].row_id).toBe("row-31");
      expect(client.getQueryState(firstPage).isInvalidated).toBe(true);
      expect(client.getQueryData(firstPage).data.result.table).toBe(table);
      expect(
        view.getByRole("status", { name: /Run Prompt:/ }),
      ).toHaveAccessibleName("Run Prompt: " + status);
      const settled = server.requests.length;
      await advance(10000);
      expect(server.requests).toHaveLength(settled);
    },
  );

  it.each(["cached", "delayed"])(
    "ignores a %s terminal block during a rerun",
    async (kind) => {
      server.isDone = () => true;
      server.columns = [PROMPT];
      const client = createClient();
      const view = renderGrid(client);
      await advance(1000);
      server.columns = [{ ...PROMPT, status: "Completed" }];
      if (kind === "cached") {
        client.setQueryData(getDatasetQueryKey("dataset-1", 1, [], [], ""), {
          data: {
            result: {
              column_config: server.columns,
              table: [{ row_id: "row-31" }],
              metadata: { total_rows: 31 },
            },
          },
        });
      } else {
        server.delayMs = () => 1500;
      }
      const before = server.requests.length;
      const { load, success } = nextBlock();
      await advance(250);
      expect(server.requests.length - before).toBe(kind === "cached" ? 0 : 1);
      server.delayMs = () => 0;
      server.columns = [PROMPT];
      if (kind === "delayed")
        void client.refetchQueries({ queryKey: firstPage, exact: true });
      await advance(2000);
      await load;
      expect(success).toHaveBeenCalledOnce();
      expect(
        view.getByRole("status", { name: /Run Prompt:/ }),
      ).toHaveAccessibleName("Run Prompt: Running");
      server.columns = [{ ...PROMPT, status: "Failed" }];
      await advance(6000);
      expect(
        view.getByRole("status", { name: /Run Prompt:/ }),
      ).toHaveAccessibleName("Run Prompt: Failed");
    },
  );

  it.each([
    ["Running", "Completed", ""],
    ["Queued", "Failed", "reply"],
  ])(
    "updates the Run Prompt leaf header from %s to %s on poll",
    async (initial, terminal, search) => {
      server.isDone = () => true;
      const prompt = {
        ...COLUMNS[0],
        origin_type: "run_prompt",
        source_id: "prompt-1",
        data_type: "text",
        is_visible: true,
      };
      server.columns = [{ ...prompt, status: initial }];
      const view = renderGrid();
      await advance(1000);
      expect(
        view.getByRole("status", { name: "Run Prompt: " + initial }),
      ).toBeInTheDocument();
      // A search makes the polled page key differ from the header query.
      useDevelopSearchStore.getState().setSearch(search);
      server.columns = [{ ...prompt, status: terminal }];
      await advance(6000);
      expect(
        view.getByRole("status", { name: "Run Prompt: " + terminal }),
      ).toBeInTheDocument();
      expect(view.queryByLabelText("Run Prompt: " + initial)).toBeNull();
    },
  );

  it("does not let an old terminal response stop polling a rerun", async () => {
    server.isDone = () => true;
    const prompt = {
      ...COLUMNS[0],
      origin_type: "run_prompt",
      data_type: "text",
      is_visible: true,
      status: "Running",
    };
    server.columns = [prompt];
    const client = createClient();
    const view = renderGrid(client);
    await advance(1000);
    useDevelopSearchStore.getState().setSearch("reply");
    server.delayMs = (_, kind) => (kind === "page" ? 2500 : 0);
    server.columns = [{ ...prompt, status: "Completed" }];
    await advance(5000);
    // The unfiltered page was refetched after the user started a new run.
    server.columns = [prompt];
    server.delayMs = () => 0;
    void client.refetchQueries({
      queryKey: getDatasetQueryKey("dataset-1", 0, [], [], ""),
      exact: true,
    });
    await advance(2500);
    expect(
      view.getByRole("status", { name: "Run Prompt: Running" }),
    ).toBeInTheDocument();
    server.columns = [{ ...prompt, status: "Failed" }];
    await advance(5000);
    expect(
      view.getByRole("status", { name: "Run Prompt: Failed" }),
    ).toBeInTheDocument();
  });

  it("follows rows that are still on their way until all are in", async () => {
    server.isDone = () => true;
    let there = 2;
    getMock.mockImplementation(async (url, options) => {
      const response = await detailResponse(url, options);
      const { result } = response.data;
      if (result.table) {
        result.table = result.table.slice(0, there);
        result.metadata = {
          total_rows: there,
          // Said only while more are on their way.
          ...(there < ROW_IDS.length ? { expected_rows: ROW_IDS.length } : {}),
        };
      }
      return response;
    });
    renderGrid();
    await advance(1000);
    expect(gridRowIds()).toEqual(["row-1", "row-2"]);
    there = 3;
    await advance(7000);
    expect(gridRowIds()).toEqual(ROW_IDS);
    // And looks no more once they are.
    const settled = server.requests.length;
    await advance(15000);
    expect(server.requests).toHaveLength(settled);
  });

  it("waits for a mounted grid before refreshing rows", async () => {
    const client = createClient();
    client.setQueryData(getDatasetQueryKey("dataset-1", 0, [], [], ""), {
      data: { result: { datasetConfig: { isSdk: true }, table: [] } },
    });
    renderGrid(client);
    await advance(6000);
    expect(gridState.api).toBeNull();
    expect(server.requests).toEqual(["columns:processing"]);
  });

  it("discards a manual row refresh that resolves after grid unmount", async () => {
    const error = vi.spyOn(logger, "error");
    try {
      const view = renderGrid();
      await advance(1000);
      expect(gridRowIds()).toEqual(PLACEHOLDER_IDS);
      const beforePoll = server.requests.length;
      server.delayMs = (_request, kind) => (kind === "page" ? 3000 : 0);
      await advance(5500);
      expect(server.requests.slice(beforePoll)).toContain("page:processing");

      view.unmount();
      const afterUnmount = server.requests.length;
      await advance(5000);
      expect(server.requests).toHaveLength(afterUnmount);
      expect(error).not.toHaveBeenCalledWith(
        "[refreshRowsManual] failed",
        expect.anything(),
      );
    } finally {
      error.mockRestore();
    }
  });

  it("replaces the placeholder rows once processing finishes", async () => {
    let finished = false;
    server.isDone = () => finished;
    renderGrid();
    await advance(1000);
    expect(gridRowIds()).toEqual(PLACEHOLDER_IDS);

    finished = true;
    await advance(30000);

    expect(gridRowIds()).toEqual(ROW_IDS);
  });

  it("replaces them at the flip when processing ends between a poll's page and column reads", async () => {
    // As in the failed e2e run: the first poll's (5s) page reads still see
    // the upload processing and its column-config read sees it done. The
    // filter box's refetch left that processing page in the cache as fresh;
    // the grid refresh fired by the column config must not serve it.
    let columnReads = 0;
    server.isDone = (_request, kind) => {
      if (kind === "columns") columnReads += 1;
      return columnReads >= 2;
    };
    renderGrid();
    await advance(1000);
    expect(gridRowIds()).toEqual(PLACEHOLDER_IDS);

    await advance(8000);

    // Still before the next poll (10s), which would otherwise recover it.
    expect(columnReads).toBe(2);
    expect(gridRowIds()).toEqual(ROW_IDS);
  });

  it("replaces them when a page read from before processing ended lands late", async () => {
    // The first page read (request 0) takes 6s; processing ends before the
    // poll's reads, and the grid refresh fired by the column config joins
    // that still-pending read and gets the placeholders back.
    server.isDone = (request) => request >= 2;
    server.delayMs = (request, kind) =>
      kind === "page" && request === 0 ? 6000 : 50;
    renderGrid();

    await advance(30000);

    expect(gridRowIds()).toEqual(ROW_IDS);
  });
});

// The bar deletes what the filters leave at that moment, and with none left it
// deletes the whole dataset. Its select all must not outlive its filters.
describe("DevelopDataV2 select all when the filters change", () => {
  const column = {
    id: "col-a",
    name: "question",
    eval_tag: [],
    is_frozen: null,
    is_visible: true,
    data_type: "text",
    source_type: "text",
    origin_type: "OTHERS",
    source_id: null,
    average_score: null,
    order_index: 0,
    status: "Completed",
    metadata: { run_prompt: false, run_prompt_id: [] },
    choices_map: {},
    reason_column: false,
    is_numeric_eval: false,
    is_numeric_eval_percentage: false,
  };
  // GetDatasetTableView's answer (develop_dataset.py): three rows, two of
  // them left by a filter.
  const tableAnswer = (_url, { params }) => {
    if (params.column_config_only)
      return Promise.resolve({
        data: { status: true, result: { column_config: [column] } },
      });
    const filtered = JSON.parse(params.filters ?? "[]").length > 0;
    const ids = filtered ? ROW_IDS.slice(0, 2) : ROW_IDS;
    return Promise.resolve({
      data: {
        status: true,
        result: {
          metadata: {
            dataset_name: "Select all",
            total_rows: ids.length,
            total_pages: 1,
            page_size: params.page_size,
            current_page_index: params.current_page_index,
            has_more: false,
            next_page_index: null,
            next_cursor: null,
            is_exact: false,
            snapshot_bound: false,
            error_messages: [],
            status: { dataset_status: "Completed" },
          },
          column_config: [column],
          table: ids.map((row_id, order) => ({
            row_id,
            order,
            "col-a": {
              cell_id: `cell-${row_id}`,
              cell_value: "reply",
              metadata: {
                response_time_ms: null,
                token_count: null,
                annotation: null,
              },
              status: "pass",
              value_infos: null,
              feedback_info: null,
            },
          })),
          dataset_config: {},
          synthetic_dataset: false,
          failure_reason: null,
          is_processing_data: false,
          synthetic_dataset_percentage: 100,
          synthetic_regenerate: false,
        },
      },
    });
  };
  const filterBy = (filterValue) =>
    useDevelopFilterStore.getState().setFilters([
      {
        id: "f1",
        columnId: "col-a",
        filterConfig: { filterType: "text", filterOp: "equals", filterValue },
      },
    ]);
  const setView = (patch) =>
    useDataGridViewStore.setState((s) => ({
      views: {
        ...s.views,
        "dataset-1": { ...s.view("dataset-1"), ...patch },
      },
    }));
  const stored = () => {
    const { selectAll, toggledNodes } = useDevelopSelectedRowsStore.getState();
    return { selectAll, toggledNodes };
  };
  const select = async (selection) => {
    act(() => gridState.api.setServerSideSelectionState(selection));
    await advance(250);
    expect(stored()).toEqual(selection);
  };
  const NONE = { selectAll: false, toggledNodes: [] };
  const ALL_BUT_ONE = { selectAll: true, toggledNodes: ["row-1"] };

  const resetStores = () => {
    useDevelopFilterStore.getState().resetFilters();
    useDevelopSearchStore.getState().setSearch("");
    useDevelopSelectedRowsStore.setState(NONE);
    useDataGridViewStore.setState({ views: {} });
    useAsOfViewStore.setState({ views: {} });
    window.history.replaceState(null, "", "/");
  };

  beforeEach(() => {
    vi.useFakeTimers();
    resetStores();
    gridState.api = null;
    getMock.mockReset();
    getMock.mockImplementation(tableAnswer);
  });

  afterEach(() => {
    resetStores();
    vi.useRealTimers();
  });

  // The chips and the filter panel change the store and then tell the grid;
  // a column rename or type change only resets the store.
  it.each([
    ["is removed", () => useDevelopFilterStore.getState().resetFilters()],
    ["gets another value", () => filterBy("other")],
    ["is joined by a split", () => setView({ splitIds: ["split-1"] })],
  ])("clears it at once when the filter %s", async (_label, change) => {
    filterBy("reply");
    // The dataset page's grid: only it reads splits.
    renderGrid(undefined, { versioned: true });
    await advance(1000);
    expect(gridRowIds()).toEqual(ROW_IDS.slice(0, 2));
    await select(ALL_BUT_ONE);

    // No time passes: the bar must not act on the old count before the grid
    // has read the new rows.
    act(change);
    expect(stored()).toEqual(NONE);
    expect(gridState.api.getServerSideSelectionState()).toEqual(NONE);

    act(() => gridState.api.onFilterChanged());
    await advance(1000);
    expect(stored()).toEqual(NONE);
  });

  it("clears it when a first filter comes on", async () => {
    renderGrid();
    await advance(1000);
    await select(ALL_BUT_ONE);
    act(() => filterBy("reply"));
    expect(stored()).toEqual(NONE);
  });

  it("keeps rows ticked one by one", async () => {
    filterBy("reply");
    renderGrid();
    await advance(1000);
    const ticked = { selectAll: false, toggledNodes: ["row-1"] };
    await select(ticked);
    act(() => useDevelopFilterStore.getState().resetFilters());
    expect(stored()).toEqual(ticked);
    expect(gridState.api.getServerSideSelectionState()).toEqual(ticked);
  });

  it("clears it when the grid turns to the rows added since a version, and back", async () => {
    renderGrid(undefined, { versioned: true });
    await advance(1000);
    await select(ALL_BUT_ONE);
    const addedSince = (value) =>
      useAsOfViewStore.getState().setView("dataset-1", { addedSince: value });
    act(() => addedSince(5));
    expect(stored()).toEqual(NONE);
    expect(gridState.api.getServerSideSelectionState()).toEqual(NONE);

    act(() => useDevelopSelectedRowsStore.setState(ALL_BUT_ONE));
    act(() => addedSince(null));
    expect(stored()).toEqual(NONE);
  });

  it("clears it when the URL opens a version, and when it leaves it", async () => {
    let setParams;
    const Probe = () => {
      [, setParams] = useSearchParams();
      return null;
    };
    renderGrid(undefined, { versioned: true, extra: <Probe /> });
    await advance(1000);
    // A browser router and the address bar move together.
    const open = (version) =>
      act(() => {
        window.history.replaceState(null, "", version ? `/?${version}` : "/");
        setParams(new URLSearchParams(version));
      });
    act(() => useDevelopSelectedRowsStore.setState(ALL_BUT_ONE));
    open("version=5");
    expect(stored()).toEqual(NONE);
    act(() => useDevelopSelectedRowsStore.setState(ALL_BUT_ONE));
    open("");
    expect(stored()).toEqual(NONE);
  });

  it("clears it when a sort comes on: the table may leave rows out", async () => {
    renderGrid();
    await advance(1000);
    await select(ALL_BUT_ONE);
    act(() =>
      gridState.api.applyColumnState({
        state: [{ colId: "col-a", sort: "desc" }],
      }),
    );
    await advance(1000);
    expect(stored()).toEqual(NONE);
    expect(gridState.api.getServerSideSelectionState()).toEqual(NONE);
    expect(gridState.api.getGridOption("context").shownKey).toBe(
      describeShownRows("dataset-1", {
        versioned: false,
        sort: [{ column_id: "col-a", type: "descending" }],
      }).key,
    );
  });

  it("does not turn 'every row unticked' into 'every row but these'", async () => {
    renderGrid();
    await advance(1000);
    act(() =>
      gridState.api.setServerSideSelectionState({
        selectAll: true,
        toggledNodes: ROW_IDS,
      }),
    );
    await advance(250);
    expect(stored()).toEqual(NONE);
  });

  it("says which rows its count is of", async () => {
    renderGrid();
    await advance(1000);
    const context = () => gridState.api.getGridOption("context");
    expect(context()).toMatchObject({
      totalRowCount: 3,
      shownKey: describeShownRows("dataset-1", { versioned: false }).key,
    });
    act(() => filterBy("reply"));
    // The filter is on, the count is still the earlier read's.
    expect(context().shownKey).not.toBe(
      describeShownRows("dataset-1", { versioned: false }).key,
    );
    act(() => gridState.api.onFilterChanged());
    await advance(1000);
    expect(context()).toMatchObject({
      totalRowCount: 2,
      shownKey: describeShownRows("dataset-1", { versioned: false }).key,
    });
  });

  it("keeps it when the view changes but not its rows", async () => {
    filterBy("reply");
    renderGrid();
    await advance(1000);
    await select(ALL_BUT_ONE);
    act(() => {
      setView({ density: "compact" });
      useDevelopFilterStore.getState().setDevelopFilterOpen(true);
    });
    await advance(250);
    expect(stored()).toEqual(ALL_BUT_ONE);
  });
});

describe("DevelopDataV2 cells of the dataset page", () => {
  let rowMeta;
  let search;
  const Probe = () => {
    [search] = useSearchParams();
    return null;
  };

  beforeEach(() => {
    vi.useFakeTimers();
    gridState.api = null;
    server.requests = [];
    server.columns = COLUMNS;
    server.isDone = () => true;
    server.delayMs = () => 0;
    rowMeta = { status: "draft" };
    getMock.mockReset();
    // attach_row_meta (dataset_grid_rows.py) sets a row's status, splits,
    // source and times there.
    getMock.mockImplementation(async (url, config) => {
      const answer = await detailResponse(url, config);
      answer.data.result.table?.forEach((row, order) => {
        Object.assign(row, { order, row_meta: { ...rowMeta } });
      });
      return answer;
    });
  });

  afterEach(() => {
    act(() => gridState.api?.deselectAll());
    useDevelopSelectedRowsStore.setState({
      selectAll: false,
      toggledNodes: [],
    });
    vi.useRealTimers();
  });

  const openPage = async () => {
    const client = createClient();
    const view = renderGrid(client, { versioned: true, extra: <Probe /> });
    await advance(1000);
    const cell = (colId) =>
      view.container.querySelector(`[row-id="row-1"] [col-id="${colId}"]`);
    expect(cell("col-a")).not.toBeNull();
    return { client, cell };
  };

  it("redraws the system cells of a row that was read again", async () => {
    const { client, cell } = await openPage();
    // Row is the one system cell this narrow test grid draws.
    const shown = (status) =>
      cell("system:order").querySelector(
        `[data-testid="row-status-${status}"]`,
      );
    expect(shown("draft")).not.toBeNull();

    rowMeta = { status: "needs_review" };
    await client.invalidateQueries({ refetchType: "none" });
    act(() => gridState.api.refreshServerSide({ purge: false }));
    await advance(1000);
    expect(gridState.api.getRowNode("row-1").data.row_meta).toEqual(rowMeta);
    expect(shown("needs_review")).not.toBeNull();
    expect(shown("draft")).toBeNull();
  });

  it("ticks the row with Space, and keeps letters from starting an edit", async () => {
    const { cell } = await openPage();
    const press = (key) => fireEvent.keyDown(cell("col-a"), { key });
    act(() => {
      // Cancelled: the page does not scroll.
      expect(press(" ")).toBe(false);
    });
    expect(gridState.api.getRowNode("row-1").isSelected()).toBe(true);
    act(() => {
      press(" ");
    });
    expect(gridState.api.getRowNode("row-1").isSelected()).toBe(false);
    act(() => {
      press("a");
    });
    expect(gridState.api.getEditingCells()).toEqual([]);
  });

  // RenderMeta's strip: time, tokens and cost, then the copy icon.
  it("opens the row from the time and tokens of a cell, not from their copy icon", async () => {
    const { cell } = await openPage();
    const strip = document.createElement("div");
    strip.className = "render-meta";
    const time = strip.appendChild(document.createElement("span"));
    const copy = strip.appendChild(document.createElement("div"));
    copy.className = "render-meta-copy";
    cell("col-a").appendChild(strip);

    fireEvent.click(copy);
    await advance(500);
    expect(search.get("row")).toBeNull();

    fireEvent.click(time);
    await advance(500);
    expect(search.get("row")).toBe("row-1");
  });
});

describe("DevelopDataV2 saved-evals warm-up", () => {
  beforeEach(() => {
    vi.useFakeTimers();
    gridState.api = null;
    server.requests = [];
    server.columns = COLUMNS;
    server.isDone = () => true;
    server.delayMs = () => 0;
    getMock.mockReset();
    getMock.mockImplementation(detailResponse);
    useEvalsListMock.mockClear();
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("passes the warm-up options to the saved-evals list hook", async () => {
    renderGrid();
    await advance(250);

    expect(useEvalsListMock).toHaveBeenCalledWith(
      "dataset-1",
      { eval_type: "user" },
      "dataset",
      undefined,
      expect.objectContaining({
        refetchInterval: false,
        notifyOnChangeProps: [],
      }),
    );
  });

  it("resolves top rows with empty data while synthetic generation is in progress and purges into real rows at 100%", async () => {
    let pct = 40;
    getMock.mockReset();
    getMock.mockImplementation((_url, { params }) => {
      const kind = params.column_config_only ? "columns" : "page";
      if (kind === "columns") {
        return Promise.resolve({
          data: {
            result: { column_config: COLUMNS, is_processing_data: false },
          },
        });
      }
      return Promise.resolve({
        data: {
          result: {
            column_config: COLUMNS,
            synthetic_dataset: true,
            synthetic_dataset_percentage: pct,
            is_processing_data: false,
            table:
              pct === 100
                ? ROW_IDS.map((row_id) => ({
                    row_id,
                    "col-a": { cell_value: 1 },
                  }))
                : [],
            metadata: { total_rows: pct === 100 ? ROW_IDS.length : 0 },
          },
        },
      });
    });

    renderGrid();
    await advance(1000);
    expect(gridRowIds()).toEqual([]);

    pct = 100;
    await advance(30000);
    expect(gridRowIds()).toEqual(ROW_IDS);
  });

  it("destroys the prior datasource explicitly before replacing it and on unmount", async () => {
    const client = createClient();
    const view = renderGrid(client, { versioned: false });
    await advance(500);

    const api = gridState.api;
    const firstSource = api.getGridOption("serverSideDatasource");
    expect(firstSource).toBeTruthy();

    const events = [];
    const origDestroy = firstSource.destroy.bind(firstSource);
    firstSource.destroy = vi.fn(() => {
      events.push("destroy-first");
      origDestroy();
    });
    const origSetGridOption = api.setGridOption.bind(api);
    const setOptionSpy = vi
      .spyOn(api, "setGridOption")
      .mockImplementation((key, value) => {
        if (key === "serverSideDatasource") {
          events.push("set-datasource");
          return undefined;
        }
        return origSetGridOption(key, value);
      });

    view.rerender(
      <QueryClientProvider client={client}>
        <MemoryRouter>
          <DevelopDataV2 datasetId="dataset-2" versioned={false} />
        </MemoryRouter>
      </QueryClientProvider>,
    );
    await advance(250);

    expect(events[0]).toBe("destroy-first");
    expect(events).toContain("set-datasource");

    const secondCall = setOptionSpy.mock.calls.find(
      ([key]) => key === "serverSideDatasource",
    );
    const secondSource = secondCall?.[1];
    expect(secondSource).toBeTruthy();
    expect(secondSource).not.toBe(firstSource);

    const secondDestroySpy = vi.spyOn(secondSource, "destroy");
    view.unmount();
    expect(secondDestroySpy).toHaveBeenCalledTimes(1);
    expect(() => secondSource.destroy()).not.toThrow();

    setOptionSpy.mockRestore();
  });
});
