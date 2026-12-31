import React, { createRef, useEffect, useState } from "react";
import PropTypes from "prop-types";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

// A keyless install: AG Grid Community only. Set before any module loads, so
// ag-grid-setup registers Community and AgGridReact takes the Community path.
vi.hoisted(() => {
  globalThis.__FUTURE_AGI_AG_GRID_MODE__ = "community";
});

import { AgGridReact } from "../AgGridReact";

const ROWS = [
  { id: 1, name: "alpha" },
  { id: 2, name: "beta" },
  { id: 3, name: "gamma" },
];

const serverSideDatasource = (rows = ROWS) => ({
  getRows: vi.fn((params) => {
    const { startRow, endRow } = params.request;
    setTimeout(() =>
      params.success({
        rowData: rows.slice(startRow, endRow),
        rowCount: rows.length,
      }),
    );
  }),
});

function MenuHeader({ displayName, showColumnMenu }) {
  return (
    <button
      type="button"
      onClick={(event) => showColumnMenu(event.currentTarget)}
    >
      {`menu ${displayName}`}
    </button>
  );
}
MenuHeader.propTypes = {
  displayName: PropTypes.string,
  showColumnMenu: PropTypes.func,
};

function StatefulDetail({ data, belowGrid }) {
  const [first] = useState(data?.name);
  return <div>{`${belowGrid ? "under the grid" : "in a row"}: ${first}`}</div>;
}
StatefulDetail.propTypes = {
  data: PropTypes.object,
  belowGrid: PropTypes.bool,
};

// Like the app's panels, it follows the grid through grid events.
function CountPanel({ api, label }) {
  const [count, setCount] = useState(() => api.getDisplayedRowCount());
  useEffect(() => {
    const update = () => setCount(api.getDisplayedRowCount());
    api.addEventListener("modelUpdated", update);
    return () => {
      if (!api.isDestroyed()) api.removeEventListener("modelUpdated", update);
    };
  }, [api]);
  return <span>{`${label}: ${count}`}</span>;
}
CountPanel.propTypes = { api: PropTypes.object, label: PropTypes.string };

function Detail({ data }) {
  return <div>{`detail of ${data?.name}`}</div>;
}
Detail.propTypes = { data: PropTypes.object };

const gridMessages = (spy) =>
  spy.mock.calls
    .map((args) => args.map(String).join(" "))
    .filter((text) => /AG Grid|License|ag-grid|watermark/i.test(text));

describe("AgGridReact without an AG Grid licence key", () => {
  let errorSpy;
  let warnSpy;

  beforeEach(() => {
    errorSpy = vi.spyOn(console, "error");
    warnSpy = vi.spyOn(console, "warn");
  });

  afterEach(() => {
    errorSpy.mockRestore();
    warnSpy.mockRestore();
  });

  it("builds a server-side grid with Enterprise options on Community, with no AG Grid message", async () => {
    const ref = createRef();
    const deleteColumn = vi.fn();
    const mainMenuItems = vi.fn((params) => [
      { name: "Delete Column", action: () => deleteColumn(params.column) },
      "separator",
      "sortAscending",
      "columnChooser",
    ]);
    const datasource = serverSideDatasource();
    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          ref={ref}
          rowModelType="serverSide"
          serverSideDatasource={datasource}
          serverSideInitialRowCount={10}
          suppressServerSideFullWidthLoadingRow
          isApplyServerSideTransaction={() => true}
          cacheBlockSize={50}
          maxBlocksInCache={10}
          getRowId={({ data }) => String(data.id)}
          rowSelection={{ mode: "multiRow" }}
          cellSelection
          getMainMenuItems={() => []}
          statusBar={{
            statusPanels: [
              {
                statusPanel: CountPanel,
                statusPanelParams: { label: "rows" },
                align: "left",
              },
            ],
          }}
          columnDefs={[
            {
              field: "name",
              headerComponent: MenuHeader,
              mainMenuItems,
              editable: true,
              cellEditor: "agRichSelectCellEditor",
              cellEditorParams: { values: ["alpha", "beta"] },
              autoHeight: true,
              cellRenderer: ({ value }) => <span>{`cell ${value}`}</span>,
            },
          ]}
        />
      </div>,
    );

    await waitFor(() => expect(screen.getByText("cell gamma")).toBeTruthy());
    expect(screen.getByText("cell alpha")).toBeTruthy();
    expect(datasource.getRows).toHaveBeenCalled();
    expect(datasource.getRows.mock.calls[0][0].request.startRow).toBe(0);

    // The status bar panel renders in the footer with the grid API.
    await waitFor(() => expect(screen.getByText("rows: 3")).toBeTruthy());

    // No Enterprise licence manager runs, so there is no watermark element.
    expect(document.querySelector(".ag-watermark")).toBeNull();

    // The column's own menu opens from its header button.
    fireEvent.click(screen.getByRole("button", { name: "menu Name" }));
    const deleteItem = await screen.findByRole("menuitem", {
      name: "Delete Column",
    });
    expect(
      screen.getByRole("menuitem", { name: "Sort Ascending" }),
    ).toBeTruthy();
    expect(
      screen.queryByRole("menuitem", { name: /choose columns/i }),
    ).toBeNull();
    fireEvent.click(deleteItem);
    expect(deleteColumn).toHaveBeenCalledTimes(1);
    expect(deleteColumn.mock.calls[0][0].getColId()).toBe("name");

    // Select-all follows the server-side selection shape.
    const api = ref.current.api;
    act(() => {
      api.setServerSideSelectionState({ selectAll: true, toggledNodes: [] });
    });
    expect(
      api
        .getSelectedNodes()
        .map((n) => n.id)
        .sort(),
    ).toEqual(["1", "2", "3"]);
    act(() => {
      api.getRowNode("2").setSelected(false);
    });
    expect(api.getServerSideSelectionState()).toEqual({
      selectAll: true,
      toggledNodes: ["2"],
    });

    // Update transactions reach the loaded row.
    act(() => {
      api.applyServerSideTransaction({ update: [{ id: 1, name: "delta" }] });
    });
    await waitFor(() => expect(screen.getByText("cell delta")).toBeTruthy());

    // refreshServerSide reloads through the same datasource.
    const calls = datasource.getRows.mock.calls.length;
    act(() => {
      api.refreshServerSide({ purge: true });
    });
    await waitFor(() =>
      expect(datasource.getRows.mock.calls.length).toBeGreaterThan(calls),
    );

    expect(gridMessages(errorSpy)).toEqual([]);
    expect(gridMessages(warnSpy)).toEqual([]);
  });

  it("selects every row from the selection column's header checkbox", async () => {
    const ref = createRef();
    const onSelectionChanged = vi.fn();
    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          ref={ref}
          rowModelType="serverSide"
          serverSideDatasource={serverSideDatasource()}
          getRowId={({ data }) => String(data.id)}
          rowSelection={{ mode: "multiRow" }}
          onSelectionChanged={onSelectionChanged}
          columnDefs={[{ field: "name" }]}
        />
      </div>,
    );
    await waitFor(() => expect(screen.getByText("gamma")).toBeTruthy());
    const header = document.querySelector(
      '.ag-header-cell[col-id="ag-Grid-SelectionColumn"] input[type="checkbox"]',
    );
    expect(header).toBeTruthy();
    fireEvent.click(header);
    const api = ref.current.api;
    await waitFor(() => expect(header.checked).toBe(true));
    expect(api.getSelectedNodes()).toHaveLength(3);
    expect(api.getServerSideSelectionState()).toEqual({
      selectAll: true,
      toggledNodes: [],
    });
    await waitFor(() => expect(onSelectionChanged).toHaveBeenCalled());

    act(() => {
      api.getRowNode("3").setSelected(false);
    });
    await waitFor(() => expect(header.indeterminate).toBe(true));
    expect(api.getServerSideSelectionState()).toEqual({
      selectAll: true,
      toggledNodes: ["3"],
    });

    fireEvent.click(header);
    await waitFor(() => expect(header.checked).toBe(true));
    fireEvent.click(header);
    await waitFor(() => expect(api.getSelectedNodes()).toHaveLength(0));
    expect(api.getServerSideSelectionState()).toEqual({
      selectAll: false,
      toggledNodes: [],
    });
    expect(gridMessages(errorSpy)).toEqual([]);
    expect(gridMessages(warnSpy)).toEqual([]);
  });

  // The dataset and test run grids title their selection column with a blank
  // header of their own.
  it("keeps the select-all checkbox beside a selection header the grid brings", async () => {
    const ref = createRef();
    const OwnHeader = () => <span>own header</span>;
    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          ref={ref}
          rowModelType="serverSide"
          serverSideDatasource={serverSideDatasource()}
          getRowId={({ data }) => String(data.id)}
          rowSelection={{ mode: "multiRow" }}
          selectionColumnDef={{ pinned: "left", headerComponent: OwnHeader }}
          columnDefs={[{ field: "name" }]}
        />
      </div>,
    );
    await waitFor(() => expect(screen.getByText("gamma")).toBeTruthy());
    const header = document.querySelector(
      '.ag-header-cell[col-id="ag-Grid-SelectionColumn"]',
    );
    expect(header.textContent).toBe("own header");
    fireEvent.click(header.querySelector('input[type="checkbox"]'));
    await waitFor(() =>
      expect(ref.current.api.getServerSideSelectionState()).toEqual({
        selectAll: true,
        toggledNodes: [],
      }),
    );
    expect(ref.current.api.getSelectedNodes()).toHaveLength(3);
    expect(gridMessages(errorSpy)).toEqual([]);
    expect(gridMessages(warnSpy)).toEqual([]);
  });

  it("leaves the header without a checkbox when the grid turns it off", async () => {
    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          rowModelType="serverSide"
          serverSideDatasource={serverSideDatasource()}
          getRowId={({ data }) => String(data.id)}
          rowSelection={{ mode: "multiRow", headerCheckbox: false }}
          selectionColumnDef={{
            headerComponent: () => <span>own header</span>,
          }}
          columnDefs={[{ field: "name" }]}
        />
      </div>,
    );
    await waitFor(() => expect(screen.getByText("gamma")).toBeTruthy());
    const header = document.querySelector(
      '.ag-header-cell[col-id="ag-Grid-SelectionColumn"]',
    );
    expect(header.textContent).toBe("own header");
    expect(header.querySelector("input")).toBeNull();
  });

  it("keeps a column's menu when its definitions are read back and set again", async () => {
    const ref = createRef();
    const renameColumn = vi.fn();
    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          ref={ref}
          rowData={[{ name: "one" }]}
          columnDefs={[
            {
              field: "name",
              headerComponent: MenuHeader,
              mainMenuItems: [
                { name: "Edit Column Name", action: renameColumn },
              ],
            },
          ]}
        />
      </div>,
    );
    await waitFor(() => expect(screen.getByText("one")).toBeTruthy());
    const api = ref.current.api;
    act(() => {
      api.setGridOption("columnDefs", api.getColumnDefs());
    });
    fireEvent.click(screen.getByRole("button", { name: "menu Name" }));
    fireEvent.click(
      await screen.findByRole("menuitem", { name: "Edit Column Name" }),
    );
    expect(renameColumn).toHaveBeenCalledTimes(1);
    expect(gridMessages(errorSpy)).toEqual([]);
    expect(gridMessages(warnSpy)).toEqual([]);
  });

  // Sessions: its own header with a menu button, `filter: false` and no menu
  // items on any column.
  it("gives a column without menu items of its own the default menu", async () => {
    const ref = createRef();
    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          ref={ref}
          rowData={[{ name: "one", note: "x" }]}
          defaultColDef={{ filter: false }}
          columnDefs={[
            { field: "name", headerComponent: MenuHeader },
            { field: "note", headerComponent: MenuHeader, sortable: false },
          ]}
        />
      </div>,
    );
    await waitFor(() => expect(screen.getByText("one")).toBeTruthy());

    fireEvent.click(screen.getByRole("button", { name: "menu Name" }));
    fireEvent.click(
      await screen.findByRole("menuitem", { name: "Sort Ascending" }),
    );
    expect(
      ref.current.api.getColumnState().find((c) => c.colId === "name").sort,
    ).toBe("asc");
    await waitFor(() => expect(screen.queryByRole("menu")).toBeNull());

    // Enterprise leaves the sort items out where sorting is off.
    fireEvent.click(screen.getByRole("button", { name: "menu Note" }));
    expect(
      await screen.findByRole("menuitem", { name: "Reset Columns" }),
    ).toBeTruthy();
    expect(screen.getByRole("menuitem", { name: "Pin Left" })).toBeTruthy();
    expect(screen.queryByRole("menuitem", { name: /^Sort/ })).toBeNull();
    expect(gridMessages(errorSpy)).toEqual([]);
    expect(gridMessages(warnSpy)).toEqual([]);
  });

  it("takes a server-side datasource set through the grid API", async () => {
    const datasource = serverSideDatasource();
    const onGridReady = vi.fn((event) => {
      event.api.setGridOption("serverSideDatasource", datasource);
    });
    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          rowModelType="serverSide"
          onGridReady={onGridReady}
          getRowId={({ data }) => String(data.id)}
          columnDefs={[{ field: "name" }]}
        />
      </div>,
    );
    await waitFor(() => expect(screen.getByText("beta")).toBeTruthy());
    expect(onGridReady).toHaveBeenCalledTimes(1);
    expect(gridMessages(errorSpy)).toEqual([]);
    expect(gridMessages(warnSpy)).toEqual([]);
  });

  it("opens a master row's detail under the grid", async () => {
    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          rowModelType="serverSide"
          serverSideDatasource={serverSideDatasource()}
          getRowId={({ data }) => String(data.id)}
          masterDetail
          detailCellRenderer={Detail}
          detailRowAutoHeight
          keepDetailRows
          isRowMaster={(data) => data?.id !== 2}
          columnDefs={[{ field: "name", cellRenderer: "agGroupCellRenderer" }]}
        />
      </div>,
    );
    await waitFor(() => expect(screen.getByText("alpha")).toBeTruthy());
    const toggles = screen.getAllByRole("button", { name: "Show details" });
    // beta is not a master row.
    expect(toggles).toHaveLength(2);
    fireEvent.click(toggles[0]);
    await waitFor(() =>
      expect(screen.getByText("detail of alpha")).toBeTruthy(),
    );
    fireEvent.click(screen.getByRole("button", { name: "Hide details" }));
    await waitFor(() =>
      expect(screen.queryByText("detail of alpha")).toBeNull(),
    );
    expect(gridMessages(errorSpy)).toEqual([]);
    expect(gridMessages(warnSpy)).toEqual([]);
  });

  // The role choice in the Members detail keeps its first value.
  it("starts a fresh detail, told it is under the grid, for each master row", async () => {
    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          rowModelType="serverSide"
          serverSideDatasource={serverSideDatasource()}
          getRowId={({ data }) => String(data.id)}
          masterDetail
          detailCellRenderer={StatefulDetail}
          columnDefs={[{ field: "name", cellRenderer: "agGroupCellRenderer" }]}
        />
      </div>,
    );
    await waitFor(() => expect(screen.getByText("alpha")).toBeTruthy());
    fireEvent.click(screen.getAllByRole("button", { name: "Show details" })[0]);
    expect(await screen.findByText("under the grid: alpha")).toBeTruthy();

    // alpha's button now reads "Hide details", so the first one left is beta's.
    fireEvent.click(screen.getAllByRole("button", { name: "Show details" })[0]);
    expect(await screen.findByText("under the grid: beta")).toBeTruthy();
    expect(screen.queryByText("under the grid: alpha")).toBeNull();
  });

  it("changes a server-side grid's row height and collapses its detail through the grid API", async () => {
    const ref = createRef();
    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          ref={ref}
          rowModelType="serverSide"
          serverSideDatasource={serverSideDatasource()}
          getRowId={({ data }) => String(data.id)}
          rowHeight={40}
          masterDetail
          detailCellRenderer={Detail}
          columnDefs={[{ field: "name", cellRenderer: "agGroupCellRenderer" }]}
        />
      </div>,
    );
    await waitFor(() => expect(screen.getByText("gamma")).toBeTruthy());
    const api = ref.current.api;

    // The row-height pickers set the height on every row, then tell the grid.
    act(() => {
      api.forEachNode((node) => node.setRowHeight(80));
      api.onRowHeightChanged();
    });
    expect(api.getGridOption("rowHeight")).toBe(80);
    expect(api.getRowNode("2").rowTop).toBe(80);
    expect(api.getRowNode("3").rowTop).toBe(160);

    // Settings > Members collapses its rows when a filter changes.
    fireEvent.click(screen.getAllByRole("button", { name: "Show details" })[0]);
    await waitFor(() =>
      expect(screen.getByText("detail of alpha")).toBeTruthy(),
    );
    act(() => {
      api.collapseAll();
      api.expandAll();
    });
    await waitFor(() =>
      expect(screen.queryByText("detail of alpha")).toBeNull(),
    );
    expect(gridMessages(errorSpy)).toEqual([]);
    expect(gridMessages(warnSpy)).toEqual([]);
  });

  it("strips Enterprise options from a client-side grid and keeps its status panels", async () => {
    const AddRow = ({ api }) => (
      <button
        type="button"
        onClick={() => api.applyTransaction({ add: [{ name: "new" }] })}
      >
        Add row
      </button>
    );
    AddRow.propTypes = { api: PropTypes.object };
    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          rowData={[{ name: "one" }]}
          cellSelection
          statusBar={{ statusPanels: [{ statusPanel: AddRow }] }}
          columnDefs={[
            {
              field: "name",
              mainMenuItems: ["autoSizeThis"],
              cellEditor: "agRichSelectCellEditor",
              editable: true,
            },
          ]}
        />
      </div>,
    );
    await waitFor(() => expect(screen.getByText("one")).toBeTruthy());
    fireEvent.click(await screen.findByRole("button", { name: "Add row" }));
    await waitFor(() => expect(screen.getByText("new")).toBeTruthy());
    expect(gridMessages(errorSpy)).toEqual([]);
    expect(gridMessages(warnSpy)).toEqual([]);
  });

  it("keeps cell mouse listeners bounded across refreshes", async () => {
    const ref = createRef();
    let loads = 0;
    const datasource = {
      getRows: vi.fn((params) => {
        loads += 1;
        const version = loads;
        setTimeout(() =>
          params.success({
            rowData: [
              { id: 1, name: `alpha-${version}` },
              { id: 2, name: `beta-${version}` },
            ],
            rowCount: 2,
          }),
        );
      }),
    };

    const mouseEvents = new Set(["mouseenter", "mouseleave", "mousemove"]);
    const activeListeners = new Map();
    const origAdd = EventTarget.prototype.addEventListener;
    const origRemove = EventTarget.prototype.removeEventListener;
    const addSpy = vi
      .spyOn(EventTarget.prototype, "addEventListener")
      .mockImplementation(function addTracked(type, listener, options) {
        if (mouseEvents.has(type) && listener) {
          let byType = activeListeners.get(this);
          if (!byType) {
            byType = new Map();
            activeListeners.set(this, byType);
          }
          let set = byType.get(type);
          if (!set) {
            set = new Set();
            byType.set(type, set);
          }
          set.add(listener);
        }
        return origAdd.call(this, type, listener, options);
      });
    const removeSpy = vi
      .spyOn(EventTarget.prototype, "removeEventListener")
      .mockImplementation(function removeTracked(type, listener, options) {
        if (mouseEvents.has(type) && listener) {
          activeListeners.get(this)?.get(type)?.delete(listener);
        }
        return origRemove.call(this, type, listener, options);
      });

    try {
      const { container } = render(
        <div style={{ height: 400, width: 600 }}>
          <AgGridReact
            ref={ref}
            rowModelType="serverSide"
            serverSideDatasource={datasource}
            getRowId={({ data }) => String(data.id)}
            columnDefs={[
              { field: "name" },
              {
                field: "id",
                cellRenderer: ({ value }) => <span>{`id-${value}`}</span>,
              },
            ]}
          />
        </div>,
      );

      await waitFor(() => expect(screen.getByText("alpha-1")).toBeTruthy());

      const countCellListeners = () => {
        let total = 0;
        container.querySelectorAll(".ag-cell, .ag-cell *").forEach((node) => {
          const byType = activeListeners.get(node);
          if (!byType) return;
          byType.forEach((set) => {
            total += set.size;
          });
        });
        return total;
      };

      const api = ref.current.api;
      act(() => {
        api.refreshServerSide();
      });
      await waitFor(() => expect(screen.getByText("alpha-2")).toBeTruthy());
      const afterFirstRefresh = countCellListeners();

      for (let i = 3; i <= 7; i += 1) {
        act(() => {
          api.refreshServerSide();
        });
        await waitFor(() =>
          expect(screen.getByText(`alpha-${i}`)).toBeTruthy(),
        );
      }

      expect(countCellListeners()).toBeLessThanOrEqual(afterFirstRefresh);
      expect(gridMessages(errorSpy)).toEqual([]);
      expect(gridMessages(warnSpy)).toEqual([]);
    } finally {
      addSpy.mockRestore();
      removeSpy.mockRestore();
    }
  });

  it("shows loadingError on failed loads and recovers", async () => {
    const ref = createRef();
    let shouldFail = true;
    const datasource = {
      getRows: vi.fn((params) => {
        setTimeout(() => {
          if (shouldFail) {
            params.fail();
            return;
          }
          params.success({
            rowData: [{ id: 1, name: "recovered" }],
            rowCount: 1,
          });
        });
      }),
    };

    const { container } = render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          ref={ref}
          rowModelType="serverSide"
          serverSideDatasource={datasource}
          serverSideInitialRowCount={3}
          getRowId={({ data }) => String(data.id)}
          columnDefs={[
            { field: "name" },
            {
              field: "id",
              cellRenderer: ({ value }) => <span>{`id-${value}`}</span>,
            },
          ]}
        />
      </div>,
    );

    await waitFor(() => {
      const cells = screen.getAllByText("Unable to load rows");
      expect(cells.length).toBeGreaterThan(0);
    });
    expect(container.querySelector(".ag-skeleton-effect")).toBeNull();

    shouldFail = false;
    act(() => {
      ref.current.api.retryServerSideLoads();
    });

    await waitFor(() => expect(screen.getByText("recovered")).toBeTruthy());
    expect(screen.getByText("id-1")).toBeTruthy();
    expect(screen.queryByText("Unable to load rows")).toBeNull();
    expect(gridMessages(errorSpy)).toEqual([]);
    expect(gridMessages(warnSpy)).toEqual([]);
  });

  it("recovers after superseded loads and ignores stale fail", async () => {
    const ref = createRef();
    const pending = [];
    const makeDatasource = (label) => ({
      getRows: vi.fn((params) => {
        pending.push({ label, params });
      }),
    });

    const ds1 = makeDatasource("first");
    const ds2 = makeDatasource("second");
    const ds3 = makeDatasource("third");

    render(
      <div style={{ height: 400, width: 600 }}>
        <AgGridReact
          ref={ref}
          rowModelType="serverSide"
          serverSideDatasource={ds1}
          serverSideInitialRowCount={2}
          getRowId={({ data }) => String(data.id)}
          columnDefs={[{ field: "name" }]}
        />
      </div>,
    );

    await waitFor(() => expect(ds1.getRows).toHaveBeenCalledTimes(1));
    const api = ref.current.api;

    act(() => {
      api.setGridOption("serverSideDatasource", ds2);
    });
    await waitFor(() => expect(ds2.getRows).toHaveBeenCalledTimes(1));

    act(() => {
      api.setGridOption("serverSideDatasource", ds3);
    });

    // Both default concurrent load slots are held by ds1 and ds2; settling
    // them frees the loader for ds3 without flashing a stale error on ds3.
    act(() => {
      pending[0].params.success({
        rowData: [{ id: 1, name: "stale-first" }],
        rowCount: 1,
      });
      pending[1].params.fail();
    });

    await waitFor(() => expect(ds3.getRows).toHaveBeenCalledTimes(1));
    expect(screen.queryByText("Unable to load rows")).toBeNull();

    act(() => {
      pending[2].params.success({
        rowData: [{ id: 3, name: "fresh-third" }],
        rowCount: 1,
      });
    });

    await waitFor(() => expect(screen.getByText("fresh-third")).toBeTruthy());
    expect(screen.queryByText("Unable to load rows")).toBeNull();
    expect(screen.queryByText("stale-first")).toBeNull();
    expect(gridMessages(errorSpy)).toEqual([]);
    expect(gridMessages(warnSpy)).toEqual([]);
  });
});
