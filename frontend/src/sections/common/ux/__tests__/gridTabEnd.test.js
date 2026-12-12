import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { suppressTabAtGridEnd } from "../gridTabEnd";

// jsdom has no layout: the grid's body viewport, its rows, its footer and
// the unsaved changes bar get rectangles from a small model. Rows are 36 px
// tall, the viewport is 600 px tall and starts at the top of the window.
const ROW_PX = 36;
const ROWS = 20;
const VIEWPORT = { top: 0, bottom: 600, left: 0, right: 1200 };

const rect = ({ top, bottom, left = 0, right = 1200 }) => ({
  top,
  bottom,
  left,
  right,
  x: left,
  y: top,
  width: right - left,
  height: bottom - top,
  toJSON: () => ({}),
});

let root;
let viewport;
let cell;
let scrollTop;

function mountGrid({ barTop = null, footerTop = VIEWPORT.bottom } = {}) {
  scrollTop = 0;
  root = document.createElement("div");
  root.className = "ag-root-wrapper";
  viewport = document.createElement("div");
  viewport.className = "ag-body-viewport";
  Object.defineProperty(viewport, "scrollTop", {
    configurable: true,
    get: () => scrollTop,
    set: (v) => {
      scrollTop = v;
    },
  });
  viewport.getBoundingClientRect = () => rect(VIEWPORT);
  root.append(viewport);
  for (let i = 0; i < ROWS; i += 1) {
    const row = document.createElement("div");
    row.className = "ag-row";
    row.setAttribute("row-index", String(i));
    row.getBoundingClientRect = () =>
      rect({
        top: VIEWPORT.top + i * ROW_PX - scrollTop,
        bottom: VIEWPORT.top + (i + 1) * ROW_PX - scrollTop,
      });
    const c = document.createElement("div");
    c.className = "ag-cell";
    c.setAttribute("col-id", "expected_answer");
    c.tabIndex = -1;
    row.append(c);
    viewport.append(row);
    if (i === ROWS - 1) cell = c;
  }
  // The grid footer ("20 rows · …") right under the viewport.
  const footer = document.createElement("div");
  footer.className = "ag-status-bar";
  footer.getBoundingClientRect = () =>
    rect({ top: footerTop, bottom: footerTop + 30 });
  root.append(footer);
  document.body.append(root);
  if (barTop != null) {
    // The unsaved changes bar, pinned to the bottom of the page.
    const bar = document.createElement("div");
    bar.setAttribute("role", "status");
    bar.setAttribute("aria-label", "Unsaved changes");
    bar.setAttribute("data-toast-clear", "");
    bar.getBoundingClientRect = () =>
      rect({ top: barTop, bottom: barTop + 40, left: 360, right: 880 });
    document.body.append(bar);
  }
}

function fakeApi() {
  const columns = [
    { getColId: () => "question", isCellEditable: () => true },
    { getColId: () => "expected_answer", isCellEditable: () => true },
  ];
  return {
    getAllDisplayedColumns: () => columns,
    getDisplayedRowCount: () => ROWS,
    stopEditing: vi.fn(),
    // The grid focuses the cell element itself.
    setFocusedCell: vi.fn(() => cell.focus()),
    ensureIndexVisible: vi.fn(),
    isDestroyed: () => false,
    columns,
  };
}

function tabFromLastCell(api) {
  const event = new KeyboardEvent("keydown", { key: "Tab", cancelable: true });
  return suppressTabAtGridEnd({
    event,
    editing: true,
    api,
    node: { rowIndex: ROWS - 1, rowPinned: null },
    column: api.columns[1],
  });
}

const lastRowBottom = () => VIEWPORT.top + ROWS * ROW_PX - scrollTop;

beforeEach(() => {
  vi.useFakeTimers();
});

afterEach(() => {
  vi.useRealTimers();
  document.body.innerHTML = "";
});

describe("Tab from the last editable cell keeps that row in view", () => {
  it("scrolls the last row fully into view above the footer", () => {
    mountGrid();
    scrollTop = 55;
    const api = fakeApi();
    expect(tabFromLastCell(api)).toBe(true);
    vi.advanceTimersByTime(50);
    expect(lastRowBottom()).toBeLessThanOrEqual(VIEWPORT.bottom);
    expect(lastRowBottom()).toBeGreaterThan(VIEWPORT.bottom - ROW_PX);
  });

  it("keeps the row clear of a footer and unsaved bar that reach over the grid", () => {
    // Footer and bar together cover the bottom 70 px of the viewport.
    mountGrid({ footerTop: 560, barTop: 530 });
    scrollTop = 111;
    const api = fakeApi();
    tabFromLastCell(api);
    vi.advanceTimersByTime(50);
    expect(lastRowBottom()).toBeLessThanOrEqual(530);
    expect(lastRowBottom()).toBeGreaterThan(530 - ROW_PX);
  });

  it("brings the row back when the grid scrolls it away right after the save", () => {
    mountGrid();
    scrollTop = 120;
    const api = fakeApi();
    tabFromLastCell(api);
    vi.advanceTimersByTime(50);
    expect(lastRowBottom()).toBe(VIEWPORT.bottom);
    // The grid settles after the save and jumps back up (111 -> 55).
    scrollTop = 64;
    viewport.dispatchEvent(new Event("scroll"));
    vi.advanceTimersByTime(50);
    expect(lastRowBottom()).toBeLessThanOrEqual(VIEWPORT.bottom);
    expect(lastRowBottom()).toBeGreaterThan(VIEWPORT.bottom - ROW_PX);
  });

  it("leaves the scroll alone once the person scrolls on their own", () => {
    mountGrid();
    scrollTop = 120;
    const api = fakeApi();
    tabFromLastCell(api);
    vi.advanceTimersByTime(50);
    window.dispatchEvent(new Event("wheel"));
    scrollTop = 10;
    viewport.dispatchEvent(new Event("scroll"));
    vi.advanceTimersByTime(1000);
    expect(scrollTop).toBe(10);
  });

  it("asks the grid to render the row when it is not drawn", () => {
    mountGrid();
    const api = fakeApi();
    // The row element is gone (virtualised away) but focus stays in the grid.
    root.querySelector(`.ag-row[row-index="${ROWS - 1}"]`).remove();
    api.setFocusedCell = vi.fn(() => root.querySelector(".ag-cell").focus());
    tabFromLastCell(api);
    vi.advanceTimersByTime(50);
    expect(api.ensureIndexVisible).toHaveBeenCalledWith(ROWS - 1, "bottom");
  });
});
