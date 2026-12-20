import PropTypes from "prop-types";
import { Alert, Button, Collapse } from "@mui/material";

export function pageSelectedCount({
  pageRows = [],
  toggled = [],
  selectAll = false,
}) {
  if (!Array.isArray(pageRows) || pageRows.length === 0) return 0;
  const toggledSet = new Set(Array.isArray(toggled) ? toggled : []);
  let count = 0;
  for (const row of pageRows) {
    const id = typeof row === "object" && row !== null ? row.id : row;
    if (id == null) continue;
    const isToggled = toggledSet.has(id);
    if (selectAll ? !isToggled : isToggled) {
      count += 1;
    }
  }
  return count;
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
    if (node && node.id != null) {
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

// "Select all matching filter" opt-in banner. Appears above the
// grid when the user ticks the header "Select all" checkbox and the grid
// enters ag-grid's inverted-selection mode. Clicking the link hides the
// banner and flips the parent into filter-mode selection, which lets bulk
// actions target the full filtered set server-side via the Phase 2
// annotation-queue `selection` payload.
export default function SelectAllBanner({
  visible,
  visibleCount,
  pageRowCount,
  hasMore = false,
  totalMatching,
  totalMatchingIsLowerBound = false,
  noun = "trace",
  onSelectAll,
}) {
  const pluralize = (n, base) => (n === 1 ? base : `${base}s`);
  const effectivePageRowCount = pageRowCount ?? visibleCount;
  const allMatchingAlreadyOnPage =
    !hasMore &&
    !totalMatchingIsLowerBound &&
    effectivePageRowCount > 0 &&
    totalMatching > 0 &&
    effectivePageRowCount >= totalMatching;
  const shouldShow = Boolean(visible && !allMatchingAlreadyOnPage);
  return (
    <Collapse in={shouldShow} unmountOnExit>
      <Alert
        severity="info"
        role="status"
        icon={false}
        action={
          <Button
            size="small"
            variant="text"
            color="primary"
            onClick={onSelectAll}
          >
            {totalMatchingIsLowerBound
              ? `Select all matching ${pluralize(2, noun)} (≥${totalMatching.toLocaleString()})`
              : `Select all ${totalMatching.toLocaleString()} ${pluralize(totalMatching, noun)} matching your filter`}
          </Button>
        }
      >
        {visibleCount} {pluralize(visibleCount, noun)} on this page selected.
      </Alert>
    </Collapse>
  );
}

SelectAllBanner.propTypes = {
  visible: PropTypes.bool.isRequired,
  visibleCount: PropTypes.number.isRequired,
  pageRowCount: PropTypes.number,
  hasMore: PropTypes.bool,
  totalMatching: PropTypes.number.isRequired,
  totalMatchingIsLowerBound: PropTypes.bool,
  noun: PropTypes.string,
  onSelectAll: PropTypes.func.isRequired,
};
