export function pageSelectedRowIds({
  pageRows = [],
  toggled = [],
  selectAll = false,
}) {
  if (!Array.isArray(pageRows) || pageRows.length === 0) return [];
  const toggledSet = new Set(Array.isArray(toggled) ? toggled : []);
  const selected = [];
  for (const row of pageRows) {
    const id = typeof row === "object" && row !== null ? row.id : row;
    if (id == null) continue;
    const isToggled = toggledSet.has(id);
    if (selectAll ? !isToggled : isToggled) {
      selected.push(id);
    }
  }
  return selected;
}

export function pageSelectedCount({
  pageRows = [],
  toggled = [],
  selectAll = false,
}) {
  return pageSelectedRowIds({ pageRows, toggled, selectAll }).length;
}

export function getCurrentPageSelectedNodes(
  gridApi,
  { toggled = [], selectAll = false } = {},
) {
  if (!gridApi) return [];
  if (typeof gridApi.getDisplayedRowAtIndex !== "function") {
    return gridApi.getSelectedNodes?.() || [];
  }
  const totalDisplayed = gridApi.getDisplayedRowCount?.() || 0;
  const currentPage = gridApi.paginationGetCurrentPage?.() ?? 0;
  const pageSize = gridApi.paginationGetPageSize?.() || totalDisplayed;
  const start = Math.max(0, currentPage * pageSize);
  const end = Math.min(totalDisplayed, start + pageSize);
  const toggledSet = new Set(Array.isArray(toggled) ? toggled : []);
  const nodes = [];
  for (let i = start; i < end; i += 1) {
    const node = gridApi.getDisplayedRowAtIndex(i);
    if (!node || node.id == null || node.stub) continue;
    const isToggled = toggledSet.has(node.id);
    if (selectAll ? !isToggled : isToggled) {
      nodes.push(node);
    }
  }
  return nodes;
}

export function getCurrentPageInfo(gridApi) {
  if (!gridApi) {
    return { pageRows: [], pageRowCount: 0, isLastPage: true, hasMore: false };
  }
  const totalDisplayed = gridApi.getDisplayedRowCount?.() || 0;
  const currentPage = gridApi.paginationGetCurrentPage?.() ?? 0;
  const pageSize = gridApi.paginationGetPageSize?.() || totalDisplayed;
  const start = Math.max(0, currentPage * pageSize);
  const end = Math.min(totalDisplayed, start + pageSize);
  const pageRows = [];
  for (let i = start; i < end; i += 1) {
    const node = gridApi.getDisplayedRowAtIndex?.(i);
    if (node && node.id != null && !node.stub) {
      pageRows.push(node.id);
    }
  }
  const totalPages = gridApi.paginationGetTotalPages?.();
  const isLastPage =
    typeof totalPages === "number" && totalPages > 0
      ? currentPage >= totalPages - 1
      : end >= totalDisplayed;
  const hasMore = !isLastPage || currentPage > 0;
  return {
    pageRows,
    pageRowCount: pageRows.length || Math.max(0, end - start),
    isLastPage,
    hasMore,
  };
}
