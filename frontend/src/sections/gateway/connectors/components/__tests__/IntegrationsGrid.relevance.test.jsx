import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act } from "@testing-library/react";
import { render, screen } from "src/utils/test-utils";

import IntegrationsGrid from "../IntegrationsGrid";
import { filterApps } from "../../catalog-model";

// While a search term is on, the grid shows the apps in the order the page
// gives (most relevant first): the Status sort is set aside for the search,
// and comes back when it ends. A row a hidden field matched says why.
const { grid } = vi.hoisted(() => ({ grid: { props: null } }));

vi.mock("ag-grid-react", () => ({
  AgGridReact: (props) => {
    grid.props = props;
    return null;
  },
}));
vi.mock("src/hooks/use-ag-theme", () => ({ useAgThemeWith: () => ({}) }));

const STORED = "gateway-grid:gateway-integrations-grid-v2";

function fakeApi() {
  let columns = [
    { colId: "app", sort: null, sortIndex: null, width: 300 },
    { colId: "status", sort: "asc", sortIndex: 0, width: 160 },
  ];
  return {
    applied: [],
    getColumnState: () => columns.map((col) => ({ ...col })),
    applyColumnState(params) {
      this.applied.push(params);
      if (params.defaultState) {
        columns = columns.map((col) => ({ ...col, ...params.defaultState }));
      }
      for (const next of params.state || []) {
        columns = columns.map((col) =>
          col.colId === next.colId ? { ...col, ...next } : col,
        );
      }
    },
    userSorts(colId, sort) {
      columns = columns.map((col) => ({
        ...col,
        sort: col.colId === colId ? sort : null,
        sortIndex: col.colId === colId ? 0 : null,
      }));
    },
  };
}

const APPS = [
  {
    id: "google-calendar",
    name: "Google Calendar",
    status: "available",
    vendor: { name: "Google" },
    tags: ["calendar"],
  },
  {
    id: "microsoft-outlook",
    name: "Microsoft Outlook",
    description: "Send email and schedule meetings",
    status: "available",
    vendor: { name: "Microsoft" },
    tags: ["mail", "calendar"],
  },
];

const stored = () => JSON.parse(window.localStorage.getItem(STORED));
const sortOf = (state, colId) =>
  state.find((col) => col.colId === colId)?.sort ?? null;

function AppCells() {
  const { cellRenderer: Cell } = grid.props.columnDefs.find(
    (column) => column.colId === "app",
  );
  return (
    <div>
      {grid.props.rowData.map((data) => (
        <div key={data.id} data-testid={`cell-${data.id}`}>
          <Cell data={data} />
        </div>
      ))}
    </div>
  );
}

describe("the catalog grid while a search is on", () => {
  beforeEach(() => window.localStorage.clear());

  it("sets the Status sort aside for the search and puts it back after", () => {
    const api = fakeApi();
    const { rerender } = render(
      <IntegrationsGrid apps={APPS} onOpen={() => {}} />,
    );
    act(() => grid.props.onGridReady({ api }));
    expect(api.applied).toEqual([]);

    rerender(
      <IntegrationsGrid apps={APPS} search="calendar" onOpen={() => {}} />,
    );
    expect(api.applied).toEqual([{ defaultState: { sort: null } }]);
    expect(sortOf(api.getColumnState(), "status")).toBeNull();

    // The grid's own report of that change is not kept as the user's sort.
    grid.props.onSortChanged({ type: "sortChanged", source: "api", api });
    expect(stored()).toBeNull();
    // A resize during the search keeps the sort the user had, not none.
    grid.props.onColumnResized({
      type: "columnResized",
      source: "uiColumnResized",
      finished: true,
      api,
    });
    expect(sortOf(stored(), "status")).toBe("asc");

    rerender(<IntegrationsGrid apps={APPS} search="" onOpen={() => {}} />);
    expect(sortOf(api.getColumnState(), "status")).toBe("asc");
  });

  it("suspends prior column sort and refuses column sorting while ranking, then restores it", () => {
    const api = fakeApi();
    const apps = [
      { id: "tag", name: "Zephyr", tags: ["anvil"] },
      { id: "title", name: "Anvil" },
    ];
    const displayed = () => {
      const sort = sortOf(api.getColumnState(), "app");
      const { valueGetter, comparator } = grid.props.columnDefs[0];
      const sign = sort === "asc" ? 1 : -1;
      return (
        sort
          ? [...grid.props.rowData].sort(
              (a, b) =>
                sign *
                comparator(valueGetter({ data: a }), valueGetter({ data: b })),
            )
          : grid.props.rowData
      ).map(({ id }) => id);
    };
    const { rerender } = render(
      <IntegrationsGrid apps={apps} onOpen={() => {}} />,
    );
    act(() => grid.props.onGridReady({ api }));
    act(() => {
      api.userSorts("app", "desc");
      grid.props.onSortChanged({
        type: "sortChanged",
        source: "uiColumnSorted",
        api,
      });
    });
    expect(sortOf(stored(), "app")).toBe("desc");
    expect(displayed()).toEqual(["tag", "title"]);
    rerender(
      <IntegrationsGrid
        apps={filterApps(apps, { search: "anvil" })}
        search="anvil"
        onOpen={() => {}}
      />,
    );
    expect(sortOf(api.getColumnState(), "app")).toBeNull();
    expect(grid.props.defaultColDef.sortable).toBe(false);
    expect(displayed()).toEqual(["title", "tag"]);
    act(() => {
      api.userSorts("app", "desc");
      grid.props.onSortChanged({
        type: "sortChanged",
        source: "uiColumnSorted",
        api,
      });
    });
    expect(displayed()).toEqual(["title", "tag"]);
    expect(sortOf(api.getColumnState(), "app")).toBeNull();
    expect(sortOf(stored(), "app")).toBe("desc");
    rerender(<IntegrationsGrid apps={apps} search="" onOpen={() => {}} />);
    expect(displayed()).toEqual(["tag", "title"]);
  });

  it("keeps desktop reading order without a default sort and uses the vertical range for the continuation", () => {
    render(<IntegrationsGrid apps={APPS} onOpen={() => {}} />);
    expect(grid.props.columnDefs.map((column) => column.headerName)).toEqual([
      "App",
      "Category",
      "Auth",
      "Tier",
      "Status",
      "Actions",
    ]);
    expect(grid.props.columnDefs.every((column) => !column.initialSort)).toBe(
      true,
    );
    expect(grid.props.ensureDomOrder).toBe(true);
    expect(grid.props.animateRows).toBe(false);
    const api = {
      getVerticalPixelRange: () => ({ bottom: 70 }),
      getDisplayedRowCount: () => 2,
      getDisplayedRowAtIndex: () => ({ rowTop: 60, rowHeight: 60 }),
    };
    act(() => grid.props.onFirstDataRendered({ api }));
    expect(screen.getByText("More apps below")).toBeVisible();
    api.getVerticalPixelRange = () => ({ bottom: 120 });
    act(() => grid.props.onBodyScroll({ api }));
    expect(screen.queryByText("More apps below")).toBeNull();
  });

  it("says why a row is listed when its name does not hold the term", () => {
    render(
      <IntegrationsGrid apps={APPS} search="calendar" onOpen={() => {}} />,
    );
    render(<AppCells />);
    expect(screen.getByTestId("cell-microsoft-outlook")).toHaveTextContent(
      "Send email and schedule meetings",
    );
    expect(screen.getByTestId("cell-microsoft-outlook")).toHaveTextContent(
      "Matches tag: calendar",
    );
    expect(screen.getByTestId("cell-google-calendar")).not.toHaveTextContent(
      "Matches",
    );
    // Each app keeps its own object unless a reason is added.
    expect(grid.props.rowData[0]).toBe(APPS[0]);
  });

  it("shows no reason with no search", () => {
    render(<IntegrationsGrid apps={APPS} onOpen={() => {}} />);
    render(<AppCells />);
    expect(screen.getByTestId("cell-microsoft-outlook")).not.toHaveTextContent(
      "Matches",
    );
    expect(grid.props.rowData).toBe(APPS);
  });
});
