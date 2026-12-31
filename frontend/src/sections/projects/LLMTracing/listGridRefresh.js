import { useEffect } from "react";
import { withLiveGridApi } from "src/utils/gridApi";

// The trace and span grids keep the pages they have read, so AG Grid's own
// `refreshServerSide` gets the same rows again without a request. Only the
// grid can drop those pages. It registers how, under the ref its parent holds.
const refreshers = new WeakMap();

/**
 * @param {object} gridRef the ref the parent passed to the grid
 * @param {(purge: boolean) => void} refreshGrid drops the kept pages, goes to
 *   page 1 and reads it again
 * @param {number} page the visible page, from 1
 */
export function useListGridRefresh(gridRef, refreshGrid, page) {
  useEffect(() => {
    if (!gridRef || typeof gridRef !== "object") return undefined;
    const refresh = (purge) => {
      // As auto refresh: only a change that takes rows away or rewrites them
      // (purge) may send a reader of a later page back to page 1.
      if (purge || page <= 1) refreshGrid(purge);
    };
    refreshers.set(gridRef, refresh);
    return () => {
      if (refreshers.get(gridRef) === refresh) refreshers.delete(gridRef);
    };
  }, [gridRef, refreshGrid, page]);
}

/** Reads the list of `gridRef`'s grid again. Returns false without a grid. */
export function refreshListGrid(gridRef, { purge = false } = {}) {
  const api = gridRef?.current?.api;
  return withLiveGridApi(api, () => {
    const refresh = refreshers.get(gridRef);
    if (refresh) refresh(purge);
    else api.refreshServerSide?.({ purge });
  });
}
