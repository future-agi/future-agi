// Tab at the end of an editable grid stays in the grid.
//
// While a cell is being edited Tab / Shift+Tab commit it and AG Grid opens
// the next editable cell, along the row and then onto the next (or, with
// Shift, the previous) row. From the last editable cell of the last row
// (the first of the first, backwards) AG Grid has nowhere to go and hands
// focus to the next element on the page, so a commit leaves the keyboard on
// whatever button follows the grid. There, commit and keep focus on the
// cell: no editor opens and nothing else takes focus. Everywhere else the
// grid's own navigation is untouched.
//
// That cell is often the grid's last row, and the grid can settle a moment
// after the save (it scrolled back up, so the row sat under the footer and
// the unsaved changes bar). For a short while after the Tab the row is kept
// fully in view, clear of anything that reaches over the grid's bottom
// edge, until the person scrolls or presses a key themselves.
//
//   <AgGridReact defaultColDef={{ ..., suppressKeyboardEvent: suppressTabAtGridEnd }} />

/** True when a Tab press from this cell has a next (or previous) editable cell. */
export function hasEditableNeighbour({ api, node, column }, backwards = false) {
  if (!api?.getAllDisplayedColumns || !column || node?.rowIndex == null)
    return false;
  const columns = api.getAllDisplayedColumns() ?? [];
  const at = columns.indexOf(column);
  if (at < 0) return true;
  const inRow = backwards ? columns.slice(0, at) : columns.slice(at + 1);
  if (
    inRow.some(
      (c) => c.isCellEditable?.(node) ?? c.getColDef?.()?.editable === true,
    )
  )
    return true;
  // Another row means a wrap onto its first (last) editable cell.
  const rows = api.getDisplayedRowCount?.() ?? 0;
  const index = node.rowIndex ?? 0;
  return backwards ? index > 0 : index < rows - 1;
}

/**
 * AG Grid `suppressKeyboardEvent`. Returns true (the grid ignores the key)
 * only for the Tab it has handled itself, at the end of the grid.
 * @param {object} params  AG Grid's SuppressKeyboardEventParams
 * @returns {boolean}
 */
export function suppressTabAtGridEnd(params) {
  const { event, editing, api, node, column } = params ?? {};
  if (!editing || !event || event.key !== "Tab") return false;
  if (event.metaKey || event.ctrlKey || event.altKey) return false;
  if (!api || !node || !column || node.rowIndex == null) return false;
  if (hasEditableNeighbour(params, Boolean(event.shiftKey))) return false;
  event.preventDefault();
  api.stopEditing();
  api.setFocusedCell(node.rowIndex, column, node.rowPinned);
  if (!node.rowPinned) keepRowInView(api, node.rowIndex);
  return true;
}

/** Bars pinned over the bottom of the page (the unsaved changes bar). */
const PAGE_COVERS = "[data-toast-clear]";
/** How long after the Tab a jump away from the row is undone. */
const KEEP_MS = 800;

/**
 * The lowest point of the viewport that nothing covers: the grid footer and
 * any page bar that reaches over the viewport's lower part end it there.
 */
function visibleBottom(viewport, root) {
  const v = viewport.getBoundingClientRect();
  let bottom = v.bottom;
  const covers = [
    ...root.querySelectorAll(".ag-status-bar"),
    ...document.querySelectorAll(PAGE_COVERS),
  ];
  for (const el of covers) {
    const r = el.getBoundingClientRect();
    if (!r.width || !r.height) continue;
    if (r.right <= v.left || r.left >= v.right) continue;
    // Only what reaches over the lower half (a bar, not a header).
    if (r.top >= v.bottom || r.bottom <= (v.top + v.bottom) / 2) continue;
    bottom = Math.min(bottom, Math.max(v.top, r.top));
  }
  return bottom;
}

/** Scrolls the grid just enough that the row shows in full. */
function revealRow(api, root, rowIndex) {
  const viewport = root.querySelector(".ag-body-viewport");
  if (!viewport) return;
  const row = viewport.querySelector(`.ag-row[row-index="${rowIndex}"]`);
  if (!row) {
    api.ensureIndexVisible?.(rowIndex, "bottom");
    return;
  }
  const v = viewport.getBoundingClientRect();
  const r = row.getBoundingClientRect();
  const bottom = visibleBottom(viewport, root);
  if (r.bottom > bottom) {
    viewport.scrollTop += Math.ceil(r.bottom - bottom);
  } else if (r.top < v.top) {
    viewport.scrollTop -= Math.ceil(v.top - r.top);
  }
}

function keepRowInView(api, rowIndex) {
  if (typeof document === "undefined") return;
  let root = null;
  let viewport = null;
  let done = false;
  const timers = [];
  const run = () => {
    if (done || api.isDestroyed?.()) return;
    if (!root?.isConnected) {
      // The grid holding the focused cell.
      root =
        document.activeElement?.closest?.(".ag-root-wrapper") ??
        document.querySelector(".ag-cell-focus")?.closest(".ag-root-wrapper");
      if (!root) return;
      const next = root.querySelector(".ag-body-viewport");
      if (next !== viewport) {
        viewport?.removeEventListener("scroll", run);
        viewport = next;
        viewport?.addEventListener("scroll", run, { passive: true });
      }
    }
    revealRow(api, root, rowIndex);
  };
  const USER_INPUT = ["wheel", "touchstart", "pointerdown", "keydown"];
  const stop = () => {
    if (done) return;
    done = true;
    timers.forEach(clearTimeout);
    viewport?.removeEventListener("scroll", run);
    USER_INPUT.forEach((type) => window.removeEventListener(type, stop, true));
  };
  USER_INPUT.forEach((type) => window.addEventListener(type, stop, true));
  // After the grid has drawn the focused cell, again once the save has
  // settled, and on every scroll in between.
  [0, 150, 400].forEach((ms) => timers.push(setTimeout(run, ms)));
  timers.push(setTimeout(stop, KEEP_MS));
}
