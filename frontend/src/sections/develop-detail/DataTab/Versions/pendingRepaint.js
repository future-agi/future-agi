// How the grid repaints when the pending change set changes.
//
// A staged cell edit repaints only its own cell. api.redrawRows() destroys
// every row element, which cancels the focus move AG Grid makes after a Tab
// commit (the next cell's editor never opens and focus falls out of the grid).
// Row-shape changes (added or deleted rows) and anything else still redraw.

/** Ops that are in exactly one of the two lists (by identity). */
function changedOps(prev, next) {
  return [
    ...next.filter((o) => !prev.includes(o)),
    ...prev.filter((o) => !next.includes(o)),
  ];
}

export function repaintForOps(api, prev, next) {
  const changed = changedOps(prev, next);
  if (
    changed.length &&
    changed.every((o) => o.op === "update_cell" && o.row_id && o.column_id)
  ) {
    changed.forEach((o) => {
      const rowNode = api.getRowNode?.(o.row_id);
      if (rowNode)
        api.refreshCells({
          rowNodes: [rowNode],
          columns: [o.column_id],
          force: true,
        });
    });
    return;
  }
  api.redrawRows();
}
