/* eslint-disable react/prop-types */
// Compare runs on a 390 px phone, Matrix tab: the task column kept its
// 260 px minimum and stayed pinned on the left, so with two runs the grid
// needed 260 + 2 × 132 = 524 px in a 372 px box. The first run's values were
// cut at the right edge and the second run sat off-screen, its left edge
// always under the pinned task column. On a phone the task column now gives
// way: two runs fit side by side, and with more runs the grid scrolls inside
// its own box with every run column fully visible beside the task column.
// From 600 px up the columns keep their widths.
import React, { createRef } from "react";
import { cleanup, render, screen } from "src/utils/test-utils";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { buildMatrixModel } from "../matrixModel";
import { CELL_WIDTH } from "../MatrixCell";

vi.mock("src/sections/common/ux/oneview/useViewportDensity", () => ({
  default: () => "regular",
}));
vi.mock("../MatrixHeader", async (importOriginal) => ({
  ...(await importOriginal()),
  HeaderLabels: () => <div>Rows</div>,
  MatrixColumnHeader: ({ run }) => <div>{run.label}</div>,
}));
vi.mock("../MatrixRowHeader", async (importOriginal) => ({
  ...(await importOriginal()),
  default: ({ row }) => <div>{row.label}</div>,
}));
vi.mock("../MatrixCell", async (importOriginal) => ({
  ...(await importOriginal()),
  default: ({ runLabel }) => <div role="gridcell">{runLabel}</div>,
}));

import MatrixGrid from "../MatrixGrid";

// The page around the grid at 390 px: 8 px margin each side, 1 px border.
const PHONE = 390;
const PHONE_GRID_BOX = PHONE - 2 * 8 - 2 * 1;

const RUNS = ["run-1", "run-4", "run-5"];
const matrixOf = (runIds) => ({
  rows: [1, 2, 3].map((n) => ({
    row_id: `row-${n}`,
    n,
    label: `T${n}`,
    cells: Object.fromEntries(
      runIds.map((id) => [id, { trials: [true], failed_evals: [[]] }]),
    ),
  })),
  columns: Object.fromEntries(
    runIds.map((id, i) => [
      id,
      { label: `#${i + 1}`, trials: 1, status: "completed" },
    ]),
  ),
});

// A window `width` px wide: min-width / max-width queries answer for it.
const viewport = (width) => {
  window.innerWidth = width;
  window.matchMedia = vi.fn().mockImplementation((query) => {
    const min = /min-width:\s*([\d.]+)px/.exec(query);
    const max = /max-width:\s*([\d.]+)px/.exec(query);
    const matches =
      (!min || width >= Number(min[1])) && (!max || width <= Number(max[1]));
    return {
      matches,
      media: query,
      onchange: null,
      addListener: vi.fn(),
      removeListener: vi.fn(),
      addEventListener: vi.fn(),
      removeEventListener: vi.fn(),
      dispatchEvent: vi.fn(),
    };
  });
};

const renderGrid = (runIds) => {
  const model = buildMatrixModel(matrixOf(runIds), {
    runIds,
    baselineId: runIds[0],
  });
  const runsById = Object.fromEntries(
    runIds.map((id, i) => [id, { run_id: id, label: `#${i + 1}` }]),
  );
  render(
    <div style={{ display: "flex", width: PHONE_GRID_BOX }}>
      <MatrixGrid
        ref={createRef()}
        model={model}
        runsById={runsById}
        colors={{}}
        columnMenu={() => null}
        onKeyDown={() => {}}
        onFocusGrid={() => {}}
        onOpenCell={() => {}}
        onHoverCell={() => {}}
        onLeaveCell={() => {}}
        onOpenRow={() => {}}
        onDelta={() => {}}
        notInVersion={() => null}
      />
    </div>,
  );
  return screen.getByRole("grid", { name: "Rows by runs" });
};

// The CSS grid's columns: `minmax(<task min>px, 420px) repeat(n, …)`.
const columnsOf = (scroller) => {
  const grid = scroller.firstElementChild;
  const template = getComputedStyle(grid).gridTemplateColumns;
  const task = /^minmax\((\d+)px,\s*(\d+)px\)/.exec(template);
  const runs = /repeat\((\d+),\s*minmax\((\d+)px,\s*1fr\)\)/.exec(template);
  return {
    template,
    taskMin: task ? Number(task[1]) : NaN,
    runCount: runs ? Number(runs[1]) : NaN,
    runMin: runs ? Number(runs[2]) : NaN,
  };
};

const saved = { innerWidth: window.innerWidth, matchMedia: window.matchMedia };
beforeEach(() => viewport(PHONE));
afterEach(() => {
  cleanup();
  window.innerWidth = saved.innerWidth;
  window.matchMedia = saved.matchMedia;
});

describe("Matrix grid on a 390 px phone", () => {
  it("scrolls sideways inside its own box, which can shrink to the screen", () => {
    const scroller = renderGrid(RUNS.slice(0, 2));
    const style = getComputedStyle(scroller);
    expect(["auto", "scroll"]).toContain(style.overflowX);
    expect(["0", "0px"]).toContain(style.minWidth);
    expect(style.maxWidth).toBe("100%");
    // What a real-browser check measures (scrollWidth vs clientWidth).
    expect(scroller.dataset.testid).toBe("matrix-grid-scroller");
  });

  it("fits two run columns beside the task column, nothing cut off", () => {
    const { taskMin, runCount, runMin } = columnsOf(
      renderGrid(RUNS.slice(0, 2)),
    );
    expect(runCount).toBe(2);
    expect(runMin).toBe(CELL_WIDTH);
    // The grid's narrowest width fits the 372 px box: no sideways scroll.
    expect(taskMin + runCount * runMin).toBeLessThanOrEqual(PHONE_GRID_BOX);
  });

  it("with three runs, shows each run column whole beside the pinned task column", () => {
    const { taskMin, runCount, runMin } = columnsOf(renderGrid(RUNS));
    expect(runCount).toBe(3);
    // Scrolled to any run, the room right of the pinned task column holds
    // a whole run column.
    expect(PHONE_GRID_BOX - taskMin).toBeGreaterThanOrEqual(runMin);
  });
});

describe("Matrix grid at 1440 px", () => {
  it("keeps the 260 px task column and 132 px run columns", () => {
    viewport(1440);
    const { template } = columnsOf(renderGrid(RUNS.slice(0, 2)));
    expect(template).toBe(
      `minmax(260px, 420px) repeat(2, minmax(${CELL_WIDTH}px, 1fr))`,
    );
  });
});
