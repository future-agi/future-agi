/* eslint-disable react/prop-types */
// OME-146 R1: the Matrix result drawer names its row 1-based (the first row
// is "Row 1"), and Escape closes it and puts focus back on the cell that
// opened it.
import React, { useState } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { act, cleanup, fireEvent, render, screen } from "src/utils/test-utils";

const rowRead = vi.hoisted(() => ({ row: null }));
vi.mock("src/api/develop/run-results", async (original) => ({
  ...(await original()),
  useResultRow: (_d, _v, id, opts) =>
    opts?.enabled && id && rowRead.row?.example_id === id
      ? { data: rowRead.row, isFetching: false }
      : { data: undefined, isFetching: false },
}));
vi.mock("src/api/develop/r2", async (original) => ({
  ...(await original()),
  useRunConfigs: () => ({ data: undefined }),
}));
vi.mock("src/api/project/trace-detail", () => ({
  useGetTraceDetail: () => ({ data: undefined }),
}));
vi.mock("src/sections/experiment-detail/matrix/useMatrixData", () => ({
  useRootCauses: () => ({ data: undefined, error: null }),
}));
vi.mock("src/sections/experiment-detail/matrix/MatrixHoverCard", () => ({
  returnedValue: () => null,
}));
vi.mock("src/sections/common/Datasets/datasetKind", async (original) => ({
  ...(await original()),
  useDatasetKind: () => ({ kind: "dataset", dataset: null, isLoading: false }),
}));
vi.mock("src/sections/common/ux/oneview/layoutPrefs", () => ({
  useLayoutPrefs: () => [{}, vi.fn()],
}));
vi.mock("src/components/iconify", () => ({ default: () => null }));
vi.mock("src/sections/common/Find/FindBar", () => ({ default: () => null }));
vi.mock("src/sections/experiment-detail/iterate/IterateFromHereButton", () => ({
  default: () => null,
}));
vi.mock(
  "src/sections/experiment-detail/results/drawer/ResultDrawerTabs",
  () => {
    const tabs = [
      {
        value: "compare",
        label: "Compare",
        Component: () => <div data-testid="compare-body">Compare body</div>,
      },
    ];
    return {
      RESULT_DRAWER_TABS: tabs,
      resultDrawerTab: () => tabs[0],
      visibleResultDrawerTabs: () => tabs,
    };
  },
);

import ResultDrawer from "../ResultDrawer";

const DATASET = "8b1c0f6e-0000-4000-8000-00000000d5e8";
const RUN = { run_id: "r1", label: "#1A", name: "Prompt run" };

const firstRow = {
  example_id: "e1",
  row_order: 0,
  inputs: { input: "Japan" },
  expected: { value: null },
  results: { r1: { status: "completed", output: "Kyoto" } },
  neighbors: { prev: null, next: null, position: 1, total: 1 },
};

function Host({ initialRow = null }) {
  const [state, setState] = useState({ row: initialRow });
  const url = {
    ...state,
    patch: (p) => setState((s) => ({ ...s, ...p })),
  };
  return (
    <ResultDrawer
      datasetId={DATASET}
      view={{}}
      runs={[RUN]}
      runsById={{ r1: RUN }}
      colors={{}}
      baselineId="r1"
      summary={{ metrics: [] }}
      url={url}
      rowIds={["e1"]}
      grid={
        <div role="grid">
          <div role="row">
            <div
              role="gridcell"
              tabIndex={-1}
              data-testid="opener-cell"
              onClick={() => url.patch({ row: "e1" })}
            >
              Japan
            </div>
          </div>
        </div>
      }
    />
  );
}

afterEach(() => {
  cleanup();
  rowRead.row = null;
});

describe("Matrix result drawer row name", () => {
  it("names the first row Row 1 in its title", () => {
    rowRead.row = firstRow;
    render(<Host initialRow="e1" />);
    expect(screen.getByText("Row 1")).toBeInTheDocument();
    expect(screen.queryByText("Row 0")).toBeNull();
  });

  it("names the third row Row 3", () => {
    rowRead.row = {
      ...firstRow,
      row_order: 2,
      neighbors: { ...firstRow.neighbors, position: 3, total: 3 },
    };
    render(<Host initialRow="e1" />);
    expect(screen.getByText("Row 3")).toBeInTheDocument();
    expect(screen.queryByText("Row 2")).toBeNull();
  });
});

describe("Matrix result drawer Escape", () => {
  it("closes the drawer and puts focus back on the cell that opened it", () => {
    rowRead.row = firstRow;
    render(<Host />);
    const cell = screen.getByTestId("opener-cell");
    act(() => cell.focus());
    fireEvent.click(cell);
    expect(screen.getByTestId("result-drawer-overlay")).toBeInTheDocument();
    // Focus moves into the drawer (e.g. onto its Close button).
    act(() => screen.getByRole("button", { name: "Close" }).focus());
    fireEvent.keyDown(document, { key: "Escape" });
    expect(screen.queryByTestId("result-drawer-overlay")).toBeNull();
    expect(document.activeElement).toBe(cell);
  });
});
