import React from "react";
import { act, cleanup, fireEvent, render, screen } from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import KnowledgeBaseSheetView from "./knowledge-base-sheet-view";

const harness = vi.hoisted(() => ({
  grid: null,
  api: null,
  post: vi.fn(),
  delete: vi.fn(),
  snackbar: vi.fn(),
  searchParams: new URLSearchParams("tab=name"),
  setSearchParams: vi.fn(),
}));

vi.mock("src/utils/axios", () => ({
  default: { post: harness.post, delete: harness.delete },
  endpoints: { knowledge: { files: "/knowledge-base/files/" } },
}));
vi.mock("src/utils/constants", () => ({
  APP_CONSTANTS: { AG_GRID_SELECTION_COLUMN: "selection" },
}));
vi.mock("src/utils/ag-grid-setup", () => ({}));
vi.mock("src/theme/sizes", () => ({ ROW_HEIGHT: { default: 40 } }));
// The real search debounce runs on fake timers, so a test can act between
// typing a search and the grid loading it.
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));
vi.mock("src/theme/ag-theme", () => ({ AG_THEME_OVERRIDES: {} }));
vi.mock("src/utils/logger", () => ({ default: { error: vi.fn() } }));
vi.mock("src/utils/utils", () => ({ formatFileSize: (size) => String(size) }));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("notistack", () => ({ enqueueSnackbar: harness.snackbar }));
vi.mock("react-router", () => ({ useParams: () => ({ knowledgeId: "kb-1" }) }));
vi.mock("react-router-dom", () => ({
  useSearchParams: () => [harness.searchParams, harness.setSearchParams],
}));
vi.mock("@tanstack/react-query", () => ({
  useMutation: ({ mutationFn, onSuccess }) => ({
    isPending: false,
    mutate: async (variables) => {
      const result = await mutationFn(variables);
      onSuccess(result, variables);
    },
  }),
}));
vi.mock("ag-grid-react", async () => {
  const { forwardRef, useImperativeHandle } = await import("react");
  return {
    AgGridReact: forwardRef((props, ref) => {
      harness.grid = props;
      useImperativeHandle(ref, () => ({ api: harness.api }));
      return null;
    }),
  };
});
vi.mock("src/components/show", () => ({
  ShowComponent: ({ condition, children }) => (condition ? children : null),
}));
vi.mock("./nav-section", () => ({ default: () => null }));
vi.mock("./status", () => ({ default: () => null }));
vi.mock("./knowledge-cells", () => ({ TitleCell: () => null }));
vi.mock("./download-file-cell", () => ({ default: () => null }));
vi.mock("../KnowledgeBaseData/CellRenderer", () => ({
  ProcessingStatusCell: () => null,
}));
vi.mock("../CreateKnowledgeBase/CreateKnowledgeBaseDrawer", () => ({
  default: () => null,
}));
vi.mock("../UseInEnvironmentDialog", () => ({ default: () => null }));
vi.mock("./edit-knowledge-base-name-dialog", () => ({ default: () => null }));
vi.mock("src/sections/develop/AddRowDrawer/CreateSyntheticData", () => ({
  default: () => null,
}));
// The toolbar shows the selection bar for a selection and the normal actions
// otherwise, as the real one does.
vi.mock("./actions", () => ({
  default: ({
    searchQuery,
    setSearchQuery,
    setOpenDeleteDialog,
    selectedAll,
    selectedFiles,
    totalRows,
    excludingIds,
  }) => (
    <>
      <input
        aria-label="Search"
        value={searchQuery}
        onChange={(event) => setSearchQuery(event.target.value)}
      />
      {selectedAll || selectedFiles?.length > 0 ? (
        <span data-testid="selection-bar">
          {selectedAll ? totalRows - excludingIds.length : selectedFiles.length}
        </span>
      ) : (
        <span data-testid="normal-toolbar" />
      )}
      <button onClick={() => setOpenDeleteDialog(true)}>Review deletion</button>
    </>
  ),
}));

function kbFiles(prefix, count) {
  return Array.from({ length: count }, (_, index) => ({
    id: `${prefix}-${index + 1}`,
    name: `${prefix}-${String(index + 1).padStart(2, "0")}.txt`,
  }));
}

const ids = (files) => files.map((file) => file.id);
const matches = kbFiles("policy", 21);
const matchIds = ids(matches);

function listing(rows = matches) {
  return {
    data: {
      result: {
        table_data: rows.slice(0, 10),
        total_rows: rows.length,
        matching_file_ids: rows.map((file) => file.id),
        status: "Completed",
      },
    },
  };
}

// A grid holding the first page of rows. Each node keeps its own selected
// flag; a page load keeps the flag of rows it still returns, as the
// server-side row model does for rows with a stable id.
function fakeGridApi() {
  let nodes = new Map();
  const makeNode = (data) => {
    const node = {
      data,
      displayed: true,
      selected: false,
      isSelected: () => node.selected,
      setSelected: (value) => {
        node.selected = value;
        harness.grid?.onRowSelected?.({ source: "api", data, node });
      },
    };
    return node;
  };
  return {
    showRows(rowData) {
      const next = new Map();
      for (const data of rowData) {
        const node = nodes.get(data.id) ?? makeNode(data);
        node.data = data;
        next.set(data.id, node);
      }
      nodes = next;
    },
    getCacheBlockState: () => ({}),
    resetColumnState: vi.fn(),
    deselectAll: vi.fn(() => {
      nodes.forEach((node) => {
        node.selected = false;
      });
    }),
    selectAll: vi.fn(),
    setNodesSelected: vi.fn(({ nodes: chosen, newValue }) => {
      chosen.forEach((node) => {
        node.selected = newValue;
      });
    }),
    forEachNode: (callback) => nodes.forEach((node) => callback(node)),
    getRowNode: (id) => nodes.get(id),
    refreshServerSide: vi.fn(),
    showNoRowsOverlay: vi.fn(),
    hideOverlay: vi.fn(),
  };
}

const isChecked = (id) => Boolean(harness.api.getRowNode(id)?.isSelected());

function firstPage() {
  return {
    request: { startRow: 0, endRow: 10, sortModel: [] },
    api: harness.api,
    success: vi.fn(({ rowData }) => harness.api.showRows(rowData)),
    fail: vi.fn(),
  };
}

async function loadRows(response = listing()) {
  harness.post.mockResolvedValueOnce(response);
  await act(async () => {
    await harness.grid.serverSideDatasource.getRows(firstPage());
  });
}

function pendingLoad() {
  let resolve;
  harness.post.mockReturnValueOnce(
    new Promise((done) => {
      resolve = done;
    }),
  );
  const source = harness.grid.serverSideDatasource;
  let load;
  act(() => {
    load = source.getRows(firstPage());
  });
  return async (response) => {
    await act(async () => {
      resolve(response);
      await load;
    });
  };
}

function typeSearch(value) {
  fireEvent.change(screen.getByRole("textbox", { name: "Search" }), {
    target: { value },
  });
}

function settleSearch() {
  act(() => {
    vi.advanceTimersByTime(300);
  });
}

function flushGrid() {
  act(() => {
    vi.advanceTimersByTime(0);
  });
}

// A click on the selection column header, settled once the grid applied it.
function clickHeader() {
  act(() => {
    harness.grid.onColumnHeaderClicked?.({
      column: { colId: "selection" },
      api: harness.api,
    });
  });
  flushGrid();
}

// The grid (de)selects every row itself: Ctrl/Cmd+A, Space or a click on the
// header checkbox. One notification per row, then one selection change.
function gridTogglesAll(newValue, source, { headerClick = false } = {}) {
  act(() => {
    harness.api.forEachNode((node) => {
      node.selected = newValue;
      harness.grid.onRowSelected?.({ source, data: node.data, node });
    });
    harness.grid.onSelectionChanged?.({ source, api: harness.api });
    if (headerClick) {
      harness.grid.onColumnHeaderClicked?.({
        column: { colId: "selection" },
        api: harness.api,
      });
    }
  });
  flushGrid();
}

const keyboardSelectAll = () => gridTogglesAll(true, "keyboardSelectAll");

// A click on one row's checkbox (also each row of a shift-click range).
function clickRow(id) {
  const node = harness.api.getRowNode(id);
  act(() => {
    node.selected = !node.selected;
    harness.grid.onRowSelected?.({
      source: "checkboxSelected",
      data: node.data,
      node,
    });
  });
}

function openDeletion(count) {
  fireEvent.click(screen.getByText("Review deletion"));
  expect(
    screen.getByText(`Delete ${count} file${count === 1 ? "" : "s"}`),
  ).toBeTruthy();
}

async function confirmDeletion(count) {
  openDeletion(count);
  await act(async () => {
    fireEvent.click(screen.getByRole("button", { name: "Delete" }));
  });
}

function expectDeleted(fileIds) {
  expect(harness.delete).toHaveBeenCalledExactlyOnceWith(
    "/knowledge-base/files/",
    { data: { kb_id: "kb-1", file_ids: fileIds } },
  );
}

function expectRefused() {
  expect(harness.delete).not.toHaveBeenCalled();
  expect(harness.snackbar).toHaveBeenCalledWith("No files selected.", {
    variant: "warning",
  });
}

beforeEach(() => {
  vi.useFakeTimers({ toFake: ["setTimeout", "clearTimeout"] });
  vi.clearAllMocks();
  harness.post.mockReset();
  harness.delete.mockReset();
  harness.delete.mockResolvedValue({});
  harness.api = fakeGridApi();
  render(<KnowledgeBaseSheetView />);
  typeSearch("policy");
  settleSearch();
});

afterEach(() => {
  cleanup();
  vi.useRealTimers();
});

describe("knowledge base filtered bulk deletion", () => {
  it.each([false, true])(
    "sends only the 21 loaded matching IDs, respecting exclusions=%s",
    async (excludeFirst) => {
      await loadRows();
      expect(harness.post).toHaveBeenCalledWith(
        "/knowledge-base/files/",
        expect.objectContaining({ search: "policy", page_size: 10 }),
      );
      clickHeader();
      if (excludeFirst) clickRow(matchIds[0]);
      await confirmDeletion(excludeFirst ? 20 : 21);
      expectDeleted(excludeFirst ? matchIds.slice(1) : matchIds);
    },
  );

  it("never checks or deletes a matching file that a refresh adds", async () => {
    await loadRows();
    clickHeader();
    const later = { id: "later-match", name: "policy-later.txt" };
    // The new file sorts first, so it lands in the loaded page.
    await loadRows(listing([later, ...matches]));
    expect(isChecked(later.id)).toBe(false);
    expect(isChecked(matchIds[0])).toBe(true);
    expect(harness.api.selectAll).not.toHaveBeenCalled();
    await confirmDeletion(21);
    expectDeleted(matchIds);
  });

  it("narrows the selection when a refresh no longer lists a selected file", async () => {
    await loadRows();
    clickHeader();
    await loadRows(listing(matches.slice(1)));
    expect(screen.getByTestId("selection-bar").textContent).toBe("20");
    await confirmDeletion(20);
    expectDeleted(matchIds.slice(1));
  });

  it("clears an explicit selection whose files a refresh removed", async () => {
    await loadRows();
    clickRow(matchIds[0]);
    expect(screen.getByTestId("selection-bar")).toBeTruthy();
    await loadRows(listing(matches.slice(1)));
    expect(screen.getByTestId("normal-toolbar")).toBeTruthy();
    await confirmDeletion(0);
    expectRefused();
  });

  it("does not fall back to a knowledge-base-wide delete when the server omits the IDs", async () => {
    const response = listing();
    delete response.data.result.matching_file_ids;
    await loadRows(response);
    clickHeader();
    expect(isChecked(matchIds[0])).toBe(false);
    await confirmDeletion(0);
    expectRefused();
  });

  it("refuses select-all for a newly typed search before the debounce fires", async () => {
    await loadRows();
    // The previous search's IDs still match the loaded search, but not the
    // one being typed.
    typeSearch("renewal");
    clickHeader();
    expect(harness.api.selectAll).not.toHaveBeenCalled();
    expect(isChecked(matchIds[0])).toBe(false);
    await confirmDeletion(0);
    expectRefused();
  });

  it("refuses a keyboard select-all for a newly typed search before the debounce fires", async () => {
    await loadRows();
    typeSearch("renewal");
    // Ctrl/Cmd+A selects the previous search's loaded rows in the grid.
    keyboardSelectAll();
    expect(isChecked(matchIds[0])).toBe(false);
    await confirmDeletion(0);
    expectRefused();
  });

  it("refuses a row picked before the debounce fires", async () => {
    await loadRows();
    typeSearch("renewal");
    clickRow(matchIds[0]);
    expect(isChecked(matchIds[0])).toBe(false);
    await confirmDeletion(0);
    expectRefused();
  });

  it("refuses select-all on a revisited search until it has loaded again", async () => {
    await loadRows();
    // policy -> renewal -> policy, without renewal ever loading: the first
    // policy result is from an earlier datasource and cannot back a selection.
    typeSearch("renewal");
    settleSearch();
    typeSearch("policy");
    settleSearch();
    const finishLoad = pendingLoad();
    clickHeader();
    expect(isChecked(matchIds[0])).toBe(false);
    expect(screen.getByTestId("normal-toolbar")).toBeTruthy();

    const reloaded = kbFiles("policy-now", 4);
    await finishLoad(listing(reloaded));
    clickHeader();
    await confirmDeletion(4);
    expectDeleted(ids(reloaded));
  });

  it("routes a keyboard select-all through the loaded matching IDs", async () => {
    await loadRows();
    keyboardSelectAll();
    await confirmDeletion(21);
    expectDeleted(matchIds);
  });

  it("follows a header checkbox click the grid applied itself", async () => {
    await loadRows();
    gridTogglesAll(true, "uiSelectAll", { headerClick: true });
    expect(screen.getByTestId("selection-bar").textContent).toBe("21");
    gridTogglesAll(false, "uiSelectAll", { headerClick: true });
    expect(screen.getByTestId("normal-toolbar")).toBeTruthy();
    await confirmDeletion(0);
    expectRefused();
  });

  it("lists each file of a fully loaded select-all and deletes only those IDs", async () => {
    const few = kbFiles("policy", 3);
    await loadRows(listing(few));
    clickHeader();
    openDeletion(3);
    for (const file of few) {
      expect(screen.getByText(file.name)).toBeTruthy();
    }
    await act(async () => {
      fireEvent.click(screen.getByRole("button", { name: "Delete" }));
    });
    expectDeleted(ids(few));
  });

  it("selects every match of a new search only once it has loaded", async () => {
    const renewals = kbFiles("renewal", 12);
    await loadRows();
    typeSearch("renewal");
    settleSearch();
    // Debounced but not yet loaded: nothing to select.
    clickHeader();
    await loadRows(listing(renewals));
    expect(harness.post).toHaveBeenLastCalledWith(
      "/knowledge-base/files/",
      expect.objectContaining({ search: "renewal" }),
    );
    expect(harness.delete).not.toHaveBeenCalled();

    // Loaded: select-all takes every match, including the unloaded second page.
    clickHeader();
    await confirmDeletion(12);
    expectDeleted(ids(renewals));
  });

  it("clears select-all on a second header click", async () => {
    await loadRows();
    clickHeader();
    clickHeader();
    expect(isChecked(matchIds[0])).toBe(false);
    await confirmDeletion(0);
    expectRefused();
  });

  it("selects every match again when the header is clicked with some unchecked", async () => {
    await loadRows();
    clickHeader();
    clickRow(matchIds[0]);
    clickHeader();
    expect(isChecked(matchIds[0])).toBe(true);
    await confirmDeletion(21);
    expectDeleted(matchIds);
  });

  it("restores the normal toolbar once every selected file is unchecked", async () => {
    const pair = kbFiles("policy", 2);
    await loadRows(listing(pair));
    clickHeader();
    expect(screen.getByTestId("selection-bar").textContent).toBe("2");
    clickRow(pair[0].id);
    clickRow(pair[1].id);
    expect(screen.queryByTestId("selection-bar")).toBeNull();
    expect(screen.getByTestId("normal-toolbar")).toBeTruthy();
    await confirmDeletion(0);
    expectRefused();
  });

  it("ignores a late response from a previous search", async () => {
    const renewals = kbFiles("renewal", 21);
    const finishPrevious = pendingLoad();

    typeSearch("renewal");
    settleSearch();
    await loadRows(listing(renewals));
    // The previous search's response, with the same match count, lands last.
    await finishPrevious(listing());

    clickHeader();
    await confirmDeletion(21);
    expectDeleted(ids(renewals));
  });

  it("ignores a late response from an earlier load of the same search", async () => {
    const stale = kbFiles("stale", 21);
    const firstSource = harness.grid.serverSideDatasource;
    const finishFirst = pendingLoad();

    // policy -> renewal -> policy: the search matches again, but the first
    // request is no longer the latest one.
    typeSearch("renewal");
    settleSearch();
    typeSearch("policy");
    settleSearch();
    expect(harness.grid.serverSideDatasource).not.toBe(firstSource);
    await loadRows();
    await finishFirst(listing(stale));

    clickHeader();
    await confirmDeletion(21);
    expectDeleted(matchIds);
  });

  it("preserves explicit single-file deletion", async () => {
    await loadRows();
    clickRow(matchIds[0]);
    await confirmDeletion(1);
    expectDeleted([matchIds[0]]);
  });
});
